# backend/services/analysis_service.py
# Cobertura (pixel do overlay), perfil de elevação / visada e busca de locais
# para repetidora.

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from collections import OrderedDict
from math import atan2, ceil, cos, radians, sin, sqrt
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, TypedDict, Union

import httpx
import numpy as np
import shapely
from fastapi.concurrency import run_in_threadpool
from PIL import Image
from scipy.ndimage import maximum_filter
from shapely.geometry import Polygon
from shapely.ops import unary_union

from backend.config import settings
from backend.exceptions import DEMProcessingError
from backend.services import cloudrf_service, dem_store
from backend.services.i18n_service import i18n_service

logger = logging.getLogger("irricontrol")


# --- Tipos Personalizados ---
class PivoInputData(TypedDict, total=False):
    nome: str
    lat: float
    lon: float
    type: str
    fora: Optional[bool]


class OverlayInputData(TypedDict):
    id: Optional[str]
    imagem_path: Union[str, Path]
    bounds: Tuple[float, float, float, float]  # (S, W, N, E)


class ElevationPoint(TypedDict):
    lat: float
    lon: float
    elev: Optional[float]
    dist: float


class BlockageInfo(TypedDict):
    lat: float
    lon: float
    elev: float
    diff: float
    dist: float


class ElevationProfileResult(TypedDict, total=False):
    perfil: List[ElevationPoint]
    bloqueio: Optional[BlockageInfo]
    ponto_mais_alto: Dict[str, Optional[float]]
    # Quanto a antena do PRIMEIRO ponto precisa subir para a visada livrar o
    # terreno em todo o trajeto (0 quando já há visada).
    altura_extra_necessaria: float


class CandidateSite(TypedDict):
    lat: float
    lon: float
    elevation: float
    has_los: bool
    distance_to_target: float
    ponto_bloqueio: Optional[Union[BlockageInfo, Dict[str, str]]]
    altura_necessaria_torre: Optional[float]


# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------
PROXIMITY_THRESHOLD_METERS = 20.0
# Busca de repetidora
MAX_DIST_REPETIDORA_ALVO_M = 1800.0
TAM_FILTRO_PICO = 5
# Dois candidatos não ficam a menos disso um do outro. Em terreno plano quase
# todo pixel é "pico" (SRTM em metros inteiros); sem isso a lista enchia de
# pontos colados no mesmo platô.
MIN_ESPACAMENTO_CANDIDATOS_M = 120.0
FOLGA_ALTURA_TORRE_M = 3.0
# Perfil de elevação
_PERFIL_PASSO_M = 30.0        # resolução do relevo (~1 arco-segundo)
_PERFIL_MAX_PASSOS = 400
# A API pública de elevação (plano B) aceita ~1 chamada por segundo.
_api_semaphore = asyncio.Semaphore(1)


# ---------------------------------------------------------------------------
# Funções Auxiliares
# ---------------------------------------------------------------------------
def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distância em metros entre dois pontos geográficos."""
    R = 6371000  # m
    phi1, phi2 = radians(lat1), radians(lat2)
    dphi = radians(lat2 - lat1)
    dlambda = radians(lon2 - lon1)
    a = sin(dphi / 2) ** 2 + cos(phi1) * cos(phi2) * sin(dlambda / 2) ** 2
    c = 2 * atan2(sqrt(a), sqrt(1 - a))
    return R * c


def _haversine_np(lat1: float, lon1: float, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """haversine() vetorizado: distância (m) de um ponto a vários."""
    R = 6371000.0
    phi1 = np.radians(lat1)
    phi2 = np.radians(lats)
    dphi = phi2 - phi1
    dlambda = np.radians(lons - lon1)
    a = np.sin(dphi / 2) ** 2 + np.cos(phi1) * np.cos(phi2) * np.sin(dlambda / 2) ** 2
    return 2 * R * np.arctan2(np.sqrt(a), np.sqrt(np.clip(1 - a, 0, None)))


def _normalize_bounds(bounds) -> Optional[Tuple[float, float, float, float]]:
    b = list(bounds)
    if len(b) != 4:
        return None
    s, w, n, e = (float(v) for v in b)
    if s > n:
        s, n = n, s
    if w > e:
        w, e = e, w
    return s, w, n, e


# ---------------------------------------------------------------------------
# Canal alpha dos overlays (em memória)
# ---------------------------------------------------------------------------
# Antes cada reavaliação abria e decodificava todos os PNGs de novo (duas vezes
# por chamada: pivôs e bombas). Agora o canal alpha fica guardado e só é relido
# se o arquivo mudar.
_ALPHA_CACHE_MAX = 16
_alpha_cache: "OrderedDict[Tuple[str, int, int], np.ndarray]" = OrderedDict()
_alpha_lock = threading.Lock()


def _get_alpha(imagem_path: Path) -> Optional[np.ndarray]:
    """Canal alpha (uint8, [linha, coluna]) do PNG de cobertura; None se o arquivo não existe."""
    try:
        st = imagem_path.stat()
    except OSError:
        return None
    key = (str(imagem_path), st.st_mtime_ns, st.st_size)
    with _alpha_lock:
        cached = _alpha_cache.get(key)
        if cached is not None:
            _alpha_cache.move_to_end(key)
            return cached
    with Image.open(imagem_path) as img:
        alpha = np.asarray(img.convert("RGBA").getchannel("A"), dtype=np.uint8).copy()
    alpha.setflags(write=False)
    with _alpha_lock:
        _alpha_cache[key] = alpha
        _alpha_cache.move_to_end(key)
        while len(_alpha_cache) > _ALPHA_CACHE_MAX:
            _alpha_cache.popitem(last=False)
    return alpha


def _covered_by_overlay(
    alpha: np.ndarray, bounds: Tuple[float, float, float, float], lats: np.ndarray, lons: np.ndarray
) -> np.ndarray:
    """True onde o pixel do overlay correspondente a (lat, lon) é opaco o bastante."""
    s, w, n, e = bounds
    delta_lon, delta_lat = e - w, n - s
    out = np.zeros(lats.shape, dtype=bool)
    if delta_lon == 0 or delta_lat == 0:
        return out
    h, wd = alpha.shape
    px = np.floor(((lons - w) / delta_lon) * wd)
    py = np.floor(((n - lats) / delta_lat) * h)
    inside = (px >= 0) & (px < wd) & (py >= 0) & (py < h)
    if inside.any():
        vals = alpha[py[inside].astype(np.int64), px[inside].astype(np.int64)]
        out[inside] = vals > settings.SIM_ALPHA_THRESHOLD
    return out


# ---------------------------------------------------------------------------
# Cobertura de pivôs / bombas
# ---------------------------------------------------------------------------
def _check_coverage_sync(
    entities: List[Dict[str, Any]],
    overlays_info: List[OverlayInputData],
    signal_sources: List[Dict[str, float]],
) -> List[Dict[str, Any]]:
    """
    Verifica cobertura usando overlays RGBA (canal alpha) + zona de segurança de proximidade.
    (Síncrona; é rodada no threadpool.)
    """
    if not entities:
        return []

    lats = np.array([float(e["lat"]) for e in entities], dtype=np.float64)
    lons = np.array([float(e["lon"]) for e in entities], dtype=np.float64)
    coberto = np.zeros(len(entities), dtype=bool)

    # 1) Zona de segurança (colado na fonte de sinal)
    for source in signal_sources or []:
        try:
            coberto |= _haversine_np(float(source["lat"]), float(source["lon"]), lats, lons) < PROXIMITY_THRESHOLD_METERS
        except (KeyError, TypeError, ValueError):
            continue

    # 2) Pixel do overlay
    for overlay_data in overlays_info or []:
        if coberto.all():
            break
        bounds = _normalize_bounds(overlay_data["bounds"])
        if bounds is None:
            logger.warning("  -> Invalid bounds for overlay: %s", overlay_data.get("bounds"))
            continue
        imagem_path = Path(overlay_data["imagem_path"])
        try:
            alpha = _get_alpha(imagem_path)
        except Exception as ex:
            logger.error("  -> Error reading overlay %s: %s", imagem_path.name, ex, exc_info=True)
            continue
        if alpha is None:
            logger.warning("  -> Image not found: %s. Skipping overlay.", imagem_path)
            continue
        coberto |= _covered_by_overlay(alpha, bounds, lats, lons)

    resultado: List[Dict[str, Any]] = []
    for entity_data, ok in zip(entities, coberto.tolist()):
        atualizado = entity_data.copy()
        atualizado["fora"] = not ok
        resultado.append(atualizado)

    logger.info(
        "  -> (Thread) Cobertura de %d entidades verificada (%d sem sinal).",
        len(entities), int((~coberto).sum()),
    )
    return resultado


async def verificar_cobertura_pivos(
    pivos: List[Dict[str, Any]],
    overlays_info: List[OverlayInputData],
    signal_sources: List[Dict[str, float]],
) -> List[Dict[str, Any]]:
    """Verifica cobertura de pivôs no threadpool."""
    return await run_in_threadpool(
        _check_coverage_sync, entities=pivos, overlays_info=overlays_info, signal_sources=signal_sources
    )


async def verificar_cobertura_bombas(
    bombas: List[Dict[str, Any]],
    overlays_info: List[OverlayInputData],
    signal_sources: List[Dict[str, float]],
) -> List[Dict[str, Any]]:
    """Verifica cobertura de bombas no threadpool."""
    return await run_in_threadpool(
        _check_coverage_sync, entities=bombas, overlays_info=overlays_info, signal_sources=signal_sources
    )


# ---------------------------------------------------------------------------
# Perfil de elevação / visada
# ---------------------------------------------------------------------------
# Visada de rádio: mesmos critérios do perfil de elevação do frontend
# (elevation-profile.js, computeLink), para os dois darem o mesmo veredito.
LOS_K_FACTOR = 4.0 / 3.0          # refração atmosférica padrão
LOS_EARTH_RADIUS_M = 6_371_000.0
LOS_FRESNEL_CLEARANCE = 0.6       # fração da 1ª zona de Fresnel que precisa estar livre
LOS_DEFAULT_FREQ_MHZ = 915.0      # templates usam 868–915 MHz (F1 varia < 3%)


def _exigencia_visada(frac: np.ndarray, dist_total_m: float, freq_mhz: float) -> np.ndarray:
    """
    Quanto (m) cada ponto do terreno "sobe" em relação à reta entre as antenas:
    a curvatura da Terra (abaulamento d1·d2/2kR) mais a folga de 0,6·F1.
    Antes a visada era só a reta geométrica: um morro rente à linha (ou a
    própria curvatura em links de vários km) passava como "visada livre".
    """
    d1 = frac * dist_total_m
    d2 = dist_total_m - d1
    abaulamento = d1 * d2 / (2.0 * LOS_K_FACTOR * LOS_EARTH_RADIUS_M)
    if dist_total_m <= 0:
        return abaulamento
    f_ghz = max(float(freq_mhz), 1.0) / 1000.0
    f1 = 17.32 * np.sqrt((d1 / 1000.0) * (d2 / 1000.0) / (f_ghz * (dist_total_m / 1000.0)))
    return abaulamento + LOS_FRESNEL_CLEARANCE * f1


def _montar_perfil(
    lats: np.ndarray, lons: np.ndarray, elev: np.ndarray, alt1: float, alt2: float,
    freq_mhz: float = LOS_DEFAULT_FREQ_MHZ,
) -> ElevationProfileResult:
    """Monta a resposta do perfil (pontos, bloqueio, ponto mais alto) a partir das elevações."""
    n = len(elev) - 1
    frac = np.arange(n + 1) / n
    topo1 = float(elev[0]) + float(alt1)
    topo2 = float(elev[-1]) + float(alt2)
    visada = topo1 + frac * (topo2 - topo1)
    dist_total = haversine(float(lats[0]), float(lons[0]), float(lats[-1]), float(lons[-1]))
    # diff > 0: o terreno (com curvatura + 0,6·F1) invade a visada nesse ponto.
    diff = elev + _exigencia_visada(frac, dist_total, freq_mhz) - visada

    ponto_bloqueio: Optional[BlockageInfo] = None
    altura_extra = 0.0
    if n >= 2:
        interior = diff[1:n]
        i_max = int(np.argmax(interior)) + 1
        if diff[i_max] > 0:
            ponto_bloqueio = {
                "lat": float(lats[i_max]),
                "lon": float(lons[i_max]),
                "elev": float(elev[i_max]),
                "diff": float(diff[i_max]),
                "dist": float(frac[i_max]),
            }
            # Subir a antena do ponto 1 em X levanta a linha de visada, na fração
            # f do trajeto, só X*(1-f). Então um obstáculo de "diff" metros em f
            # exige diff/(1-f) — e vale o pior obstáculo do caminho.
            necessario = interior / (1.0 - frac[1:n])
            altura_extra = float(max(0.0, np.max(necessario)))

    i_alto = int(np.argmax(elev))
    return {
        "perfil": [
            {"lat": float(lats[i]), "lon": float(lons[i]), "elev": float(elev[i]), "dist": float(frac[i])}
            for i in range(n + 1)
        ],
        "bloqueio": ponto_bloqueio,
        "ponto_mais_alto": {"lat": float(lats[i_alto]), "lon": float(lons[i_alto]), "elev": float(elev[i_alto])},
        "altura_extra_necessaria": altura_extra,
    }


def _amostrar_trajeto(p1: Tuple[float, float], p2: Tuple[float, float], passos: int):
    frac = np.arange(passos + 1) / passos
    lats = p1[0] + (p2[0] - p1[0]) * frac
    lons = p1[1] + (p2[1] - p1[1]) * frac
    return lats, lons


def _perfil_local_sync(
    p1: Tuple[float, float], p2: Tuple[float, float], alt1: float, alt2: float,
    freq_mhz: float = LOS_DEFAULT_FREQ_MHZ,
) -> ElevationProfileResult:
    """Perfil calculado com o relevo local (dem_store). Síncrono: rode no threadpool."""
    dist_m = haversine(p1[0], p1[1], p2[0], p2[1])
    passos = int(min(_PERFIL_MAX_PASSOS, max(settings.SIM_ELEVATION_STEPS, ceil(dist_m / _PERFIL_PASSO_M))))
    lats, lons = _amostrar_trajeto(p1, p2, passos)
    elev = dem_store.sample(lats, lons, bilinear=True)
    if np.isnan(elev).any():
        raise DEMProcessingError("Sem dados de relevo em parte do trajeto.")
    return _montar_perfil(lats, lons, elev, alt1, alt2, freq_mhz)


async def _perfil_via_api(
    p1: Tuple[float, float], p2: Tuple[float, float], alt1: float, alt2: float,
    freq_mhz: float = LOS_DEFAULT_FREQ_MHZ,
) -> ElevationProfileResult:
    """Plano B: API pública de elevação (lenta e com limite de chamadas), com cache em disco."""
    # "los:fresnel" na chave: o cache guarda o veredito; resultados do critério
    # antigo (só a reta) não podem ser reaproveitados.
    cache_key_string = (
        f"p1:{p1[0]:.6f},{p1[1]:.6f}|p2:{p2[0]:.6f},{p2[1]:.6f}|alt1:{alt1}|alt2:{alt2}"
        f"|los:fresnel|f:{freq_mhz}"
    )
    cache_hash = hashlib.sha256(cache_key_string.encode()).hexdigest()
    cache_dir = settings.ELEVATION_CACHE_PATH
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file_path = cache_dir / f"{cache_hash}.json"

    if cache_file_path.exists():
        try:
            with open(cache_file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            logger.warning("Cache de perfil corrompido (%s). Recalculando.", cache_file_path.name)

    num_passos = settings.SIM_ELEVATION_STEPS
    lats, lons = _amostrar_trajeto(p1, p2, num_passos)
    coords_param_str = "|".join(f"{la:.6f},{lo:.6f}" for la, lo in zip(lats, lons))
    url_api_elevacao = f"https://api.opentopodata.org/v1/srtm90m?locations={coords_param_str}&interpolation=cubic"

    async with _api_semaphore:
        async with await cloudrf_service.get_http_client() as client:
            try:
                response = await client.get(url_api_elevacao, timeout=20.0)
                if response.status_code == 429:
                    await asyncio.sleep(1.2)
                    response = await client.get(url_api_elevacao, timeout=20.0)
                response.raise_for_status()
                dados_api = response.json()
            except httpx.HTTPStatusError as e_http:
                logger.error("Elevation API HTTP error: %s", e_http.response.status_code)
                raise DEMProcessingError(f"API de elevação respondeu com erro (HTTP {e_http.response.status_code}).")
            except httpx.RequestError as e_req:
                logger.error("Elevation API network error: %s", e_req)
                raise DEMProcessingError(f"Falha na comunicação com a API de elevação: {e_req}")
            except Exception as e_geral:
                logger.error("Elevation API unexpected error: %s", e_geral, exc_info=True)
                raise DEMProcessingError(f"Erro inesperado ao processar dados de elevação: {e_geral}")

    results = (dados_api or {}).get("results") or []
    if len(results) != len(lats):
        raise DEMProcessingError(f"Resposta de elevação inesperada (esperado {len(lats)}, veio {len(results)}).")
    elevacoes = [res.get("elevation") for res in results]
    if any(e is None for e in elevacoes):
        raise DEMProcessingError("Dados de elevação inválidos (valor 'null' encontrado).")

    final_result = _montar_perfil(lats, lons, np.asarray(elevacoes, dtype=np.float64), alt1, alt2, freq_mhz)

    # Escrita atômica: um arquivo pela metade deixava o perfil dando erro pra sempre.
    tmp_path = cache_file_path.with_name(f"{cache_file_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(final_result, f)
        os.replace(tmp_path, cache_file_path)
    except OSError as e:
        logger.warning("Não foi possível salvar o cache do perfil: %s", e)
        tmp_path.unlink(missing_ok=True)
    return final_result


async def obter_perfil_elevacao(
    pontos: List[Tuple[float, float]], alt1: float, alt2: float,
    freq_mhz: float = LOS_DEFAULT_FREQ_MHZ,
) -> ElevationProfileResult:
    """
    Perfil de elevação entre 2 pontos (ordem importa, pois alt1/alt2 são aplicadas nos extremos).

    Usa o relevo local (tiles SRTM guardados em disco): sem chamada externa por
    perfil. Só se o tile da região não puder ser baixado é que cai na API pública.
    """
    if len(pontos) != 2:
        raise DEMProcessingError("São necessários exatamente dois pontos para o perfil de elevação.")
    p1 = (float(pontos[0][0]), float(pontos[0][1]))
    p2 = (float(pontos[1][0]), float(pontos[1][1]))
    for lat, lon in (p1, p2):
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise DEMProcessingError("Coordenadas fora do intervalo válido.")

    try:
        return await run_in_threadpool(_perfil_local_sync, p1, p2, alt1, alt2, freq_mhz)
    except DEMProcessingError as e:
        logger.warning("Relevo local indisponível (%s). Usando a API pública de elevação.", e)
        return await _perfil_via_api(p1, p2, alt1, alt2, freq_mhz)


# ---------------------------------------------------------------------------
# Busca de locais para repetidora
# ---------------------------------------------------------------------------
def _buscar_locais_sync(
    alvo_lat: float,
    alvo_lon: float,
    altura_antena: float,
    altura_receptor: float,
    overlays: List[Tuple[Path, Tuple[float, float, float, float]]],
    pivot_polygons_coords_data: Optional[List[List[Tuple[float, float]]]],
) -> List[CandidateSite]:
    """Toda a busca (relevo, picos, filtros e visada) em memória. Roda no threadpool."""
    # Só interessa o terreno a até MAX_DIST do alvo E dentro de alguma cobertura.
    d_lat = MAX_DIST_REPETIDORA_ALVO_M / 111_000.0
    d_lon = MAX_DIST_REPETIDORA_ALVO_M / (111_000.0 * max(cos(radians(alvo_lat)), 0.01))
    south, north = alvo_lat - d_lat, alvo_lat + d_lat
    west, east = alvo_lon - d_lon, alvo_lon + d_lon
    ov_s = min(b[0] for _, b in overlays)
    ov_w = min(b[1] for _, b in overlays)
    ov_n = max(b[2] for _, b in overlays)
    ov_e = max(b[3] for _, b in overlays)
    south, north = max(south, ov_s), min(north, ov_n)
    west, east = max(west, ov_w), min(east, ov_e)
    if south >= north or west >= east:
        return []  # nenhuma cobertura chega perto do alvo

    # dem_store.grid junta quantos tiles de 1° forem necessários (antes só o
    # tile do canto era baixado e fazendas na divisa de grau perdiam metade da área).
    elev, lats, lons = dem_store.grid(south, west, north, east)
    lon_grid, lat_grid = np.meshgrid(lons, lats)

    # Picos locais (NaN vira -inf pra não contaminar a janela do filtro).
    filled = np.where(np.isnan(elev), -np.inf, elev)
    vizinhanca_max = maximum_filter(filled, size=TAM_FILTRO_PICO, mode="nearest")
    mask = (filled == vizinhanca_max) & np.isfinite(filled)

    # Distância até o alvo
    dist = _haversine_np(alvo_lat, alvo_lon, lat_grid, lon_grid)
    mask &= dist <= MAX_DIST_REPETIDORA_ALVO_M
    if not mask.any():
        return []

    ys, xs = np.nonzero(mask)
    c_lat, c_lon = lat_grid[ys, xs], lon_grid[ys, xs]
    c_elev, c_dist = elev[ys, xs].astype(np.float64), dist[ys, xs]

    # Precisa estar dentro de alguma área com sinal
    em_sinal = np.zeros(c_lat.shape, dtype=bool)
    for path, bounds in overlays:
        try:
            alpha = _get_alpha(path)
        except Exception as e_img:
            logger.warning("    -> Error verifying overlay %s: %s", path.name, e_img)
            continue
        if alpha is not None:
            em_sinal |= _covered_by_overlay(alpha, bounds, c_lat, c_lon)

    # ... e fora da área irrigada dos pivôs
    keep = em_sinal
    if pivot_polygons_coords_data and keep.any():
        polys: List[Polygon] = []
        for coords in pivot_polygons_coords_data:
            if not coords or len(coords) < 3:
                continue
            try:
                poly = Polygon([(float(lon), float(lat)) for (lat, lon) in coords])
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if not poly.is_empty:
                    polys.append(poly)
            except Exception as e_shapely:
                logger.warning("  -> Error creating Shapely polygon: %s", e_shapely)
        if polys:
            area_pivos = unary_union(polys)
            keep = keep & ~shapely.contains_xy(area_pivos, c_lon, c_lat)

    c_lat, c_lon, c_elev, c_dist = c_lat[keep], c_lon[keep], c_elev[keep], c_dist[keep]
    if c_lat.size == 0:
        return []

    # Mais altos primeiro (desempate: mais perto do alvo) e SÓ ENTÃO o corte,
    # com espaçamento mínimo entre os escolhidos.
    ordem = np.lexsort((c_dist, -c_elev))
    max_candidatos = int(settings.SIM_MAX_LOS_TASKS)
    sel_lat: List[float] = []
    sel_lon: List[float] = []
    escolhidos: List[int] = []
    for idx in ordem.tolist():
        if sel_lat:
            d = _haversine_np(float(c_lat[idx]), float(c_lon[idx]), np.asarray(sel_lat), np.asarray(sel_lon))
            if float(d.min()) < MIN_ESPACAMENTO_CANDIDATOS_M:
                continue
        escolhidos.append(idx)
        sel_lat.append(float(c_lat[idx]))
        sel_lon.append(float(c_lon[idx]))
        if len(escolhidos) >= max_candidatos:
            break

    logger.info(" -> %d candidato(s) após filtros; calculando visada no relevo local...", len(escolhidos))

    sites: List[CandidateSite] = []
    for idx in escolhidos:
        lat, lon = float(c_lat[idx]), float(c_lon[idx])
        try:
            perfil = _perfil_local_sync((lat, lon), (alvo_lat, alvo_lon), altura_antena, altura_receptor)
            info_bloq: Any = perfil.get("bloqueio")
            tem_los = info_bloq is None
            altura_torre = None
            if not tem_los:
                # Altura TOTAL de torre para livrar o pior obstáculo, com folga.
                altura_torre = round(
                    float(altura_antena) + float(perfil.get("altura_extra_necessaria", 0.0)) + FOLGA_ALTURA_TORRE_M, 1
                )
        except Exception as e_los:
            tem_los, info_bloq, altura_torre = False, {"error_calculating_los": str(e_los)}, None
        sites.append({
            "lat": lat, "lon": lon,
            "elevation": float(c_elev[idx]), "distance_to_target": float(c_dist[idx]),
            "has_los": tem_los, "ponto_bloqueio": info_bloq, "altura_necessaria_torre": altura_torre,
        })

    sites.sort(key=lambda s: (not s["has_los"], -s["elevation"], s["distance_to_target"]))
    return sites[:25]


async def encontrar_locais_altos_para_repetidora(
    alvo_lat: float, alvo_lon: float, alvo_nome: str,
    altura_antena_repetidora_proposta: float, altura_receptor_pivo: float,
    active_overlays_data: List[OverlayInputData],
    pivot_polygons_coords_data: Optional[List[List[Tuple[float, float]]]] = None,
) -> List[CandidateSite]:
    logger.info("Searching repeater sites for pivot '%s' (%.5f, %.5f)", alvo_nome, alvo_lat, alvo_lon)
    if not active_overlays_data:
        return []

    overlays: List[Tuple[Path, Tuple[float, float, float, float]]] = []
    for ov in active_overlays_data:
        bounds = _normalize_bounds(ov["bounds"])
        if bounds is not None:
            overlays.append((Path(ov["imagem_path"]), bounds))
    if not overlays:
        raise DEMProcessingError("Limites de overlays ativos inválidos para busca de repetidoras.")

    try:
        return await run_in_threadpool(
            _buscar_locais_sync,
            float(alvo_lat), float(alvo_lon),
            float(altura_antena_repetidora_proposta if altura_antena_repetidora_proposta is not None else 5.0),
            float(altura_receptor_pivo if altura_receptor_pivo is not None else 3.0),
            overlays, pivot_polygons_coords_data,
        )
    except DEMProcessingError:
        raise
    except Exception as e:
        logger.error("  -> Critical error searching repeater sites: %s", e, exc_info=True)
        raise DEMProcessingError(f"Falha ao analisar o relevo da área: {e}")


# ---------------------------------------------------------------------------
# Nome de pivô novo (mantido por compatibilidade; o front já calcula localmente)
# ---------------------------------------------------------------------------
def _find_next_pivot_number(pivos: List[PivoInputData]) -> int:
    max_number = 0
    regex = re.compile(r"(\d+)$")
    for pivo in pivos:
        match = regex.search(pivo.get("nome", ""))
        if match:
            number = int(match.group(1))
            if number > max_number:
                max_number = number
    return max_number + 1


def generate_pivot_at_center(
    center_lat: float, center_lon: float,
    existing_pivos: List[PivoInputData], lang: str = "pt-br",
) -> PivoInputData:
    """Gera um novo pivô no ponto central com nome sequencial traduzido."""
    next_num = _find_next_pivot_number(existing_pivos)
    t = i18n_service.get_translator(lang)
    new_pivot_name = f"{t('entity_names.pivot')} {next_num}"
    return {
        "nome": new_pivot_name, "lat": center_lat, "lon": center_lon,
        "type": "pivo", "fora": None,
    }
