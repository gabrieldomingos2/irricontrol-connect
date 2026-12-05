# backend/routers/tiles.py

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from backend.routers.validators import client_ip
from backend.services import tile_cache

logger = logging.getLogger("irricontrol")

router = APIRouter(
    prefix="/tiles",
    tags=["Tile Proxy"],
)

GOOGLE_SATELLITE_SUBDOMAINS = ["mt0", "mt1", "mt2", "mt3"]

# Google satellite goes up to ~z22; anything beyond that isn't a real tile.
MAX_TILE_ZOOM = 22

# Reused across requests instead of opening a new HTTPS connection to Google
# per tile — with 20-30+ tiles in a single map view, a fresh TLS handshake
# each time was slow enough that the frontend's PDF-export snapshot would
# fire before every tile had finished loading, leaving visible gaps.
_client: httpx.AsyncClient | None = None

# Rapid zoom on the Leaflet map can fire dozens of tile requests in a single
# burst. Each request used to do blocking disk I/O directly on the event
# loop, which stalled Uvicorn long enough for Render's HTTP/2 edge to reset
# the connection (surfaced in the browser as ERR_HTTP2_PROTOCOL_ERROR). The
# semaphore caps how many tiles are fetched/read concurrently so the loop
# keeps servicing other requests instead of queuing behind disk/network I/O.
_CONCURRENCY_LIMIT = 16
_tile_semaphore = asyncio.Semaphore(_CONCURRENCY_LIMIT)

# A rota é aberta (o <img> do Leaflet não manda o token). Para ela não virar
# um proxy livre para o Google, cada IP pode disparar no máximo
# _MISS_LIMIT_PER_WINDOW buscas NOVAS no provedor por janela — tiles que já
# estão em cache não contam. Uma tela do mapa usa ~30 tiles; zoom/pan rápido
# e a captura do relatório ficam bem abaixo do limite.
_MISS_WINDOW_SECONDS = 60.0
_MISS_LIMIT_PER_WINDOW = 300
_MAX_TRACKED_IPS = 10_000
_misses_by_ip: dict[str, deque[float]] = {}


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=10.0,
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
        )
    return _client


async def close_client() -> None:
    """Fecha o cliente HTTP compartilhado (chamado no shutdown do app)."""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _register_miss(ip: str) -> bool:
    """Registra uma busca no provedor; False se o IP passou do limite."""
    now = time.monotonic()
    if ip not in _misses_by_ip and len(_misses_by_ip) >= _MAX_TRACKED_IPS:
        # Descarta IPs sem atividade recente para o dict não crescer sem fim.
        stale = [k for k, v in _misses_by_ip.items() if not v or now - v[-1] > _MISS_WINDOW_SECONDS]
        for stale_ip in stale:
            del _misses_by_ip[stale_ip]
    hits = _misses_by_ip.setdefault(ip, deque())
    while hits and now - hits[0] > _MISS_WINDOW_SECONDS:
        hits.popleft()
    if len(hits) >= _MISS_LIMIT_PER_WINDOW:
        return False
    hits.append(now)
    return True


def _tile_response(content: bytes, media_type: str) -> Response:
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=86400",
        },
    )


@router.get("/satellite/{z}/{x}/{y}")
async def get_satellite_tile(request: Request, z: int, x: int, y: int) -> Response:
    """
    Proxies Google satellite tiles and re-serves them with a permissive CORS
    header. The map's tile provider (Google) does not send CORS headers of
    its own, which taints any <canvas> that draws those tiles — blocking
    client-side screenshots (html2canvas) used for the PDF report's map
    snapshot. Fetching through our own origin sidesteps that restriction
    without changing what the map looks like.

    Tiles are cached to disk on first fetch, since the same area is typically
    requested again seconds later (once when the user pans/zooms, again when
    the PDF export re-fits and re-screenshots the map).
    """
    # Rota aberta (sem login): só aceita coordenadas de tile que existem,
    # senão qualquer um enche o cache em disco com z/x/y inventados.
    if not (0 <= z <= MAX_TILE_ZOOM and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise HTTPException(status_code=400, detail="Coordenadas de tile inválidas.")

    cache_path = tile_cache.tile_path(z, x, y)

    async with _tile_semaphore:
        if await request.is_disconnected():
            raise HTTPException(status_code=499, detail="Cliente desconectado.")

        cached = await anyio.to_thread.run_sync(tile_cache.read, cache_path)
        if cached is not None:
            return _tile_response(cached, "image/jpeg")

        if await request.is_disconnected():
            raise HTTPException(status_code=499, detail="Cliente desconectado.")

        if not _register_miss(client_ip(request)):
            raise HTTPException(
                status_code=429,
                detail="Muitas requisições de tiles. Tente novamente em instantes.",
                headers={"Retry-After": str(int(_MISS_WINDOW_SECONDS))},
            )

        subdomain = random.choice(GOOGLE_SATELLITE_SUBDOMAINS)
        url = f"https://{subdomain}.google.com/vt/lyrs=s&x={x}&y={y}&z={z}"

        try:
            resp = await _get_client().get(url)
        except httpx.HTTPError as e:
            logger.warning("Tile proxy fetch failed for z=%s x=%s y=%s: %s", z, x, y, e)
            raise HTTPException(status_code=502, detail="Falha ao buscar tile do provedor.")

        if resp.status_code != 200:
            # Não repassa o status do provedor como está (um 3xx/5xx do Google
            # não faz sentido para o navegador nesta rota).
            status = 404 if resp.status_code == 404 else 502
            raise HTTPException(status_code=status, detail="Tile não encontrado.")

        if await request.is_disconnected():
            raise HTTPException(status_code=499, detail="Cliente desconectado.")

        if tile_cache.has_room():
            await anyio.to_thread.run_sync(tile_cache.write, cache_path, resp.content)

        return _tile_response(resp.content, resp.headers.get("content-type", "image/jpeg"))
