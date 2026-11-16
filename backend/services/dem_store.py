# backend/services/dem_store.py
# Relevo (DEM) local: baixa os tiles SRTM de 1 grau UMA vez, guarda em disco e
# lê direto do arquivo (memmap). Usado pelo perfil de elevação / visada e pela
# busca de locais para repetidora — sem chamar API externa a cada cálculo.
#
# Fonte: "Terrain Tiles" (formato Skadi / SRTMHGT), 1 arco-segundo (~30 m):
#   https://elevation-tiles-prod.s3.amazonaws.com/skadi/S22/S22W048.hgt.gz
# Cada tile cobre 1° x 1°, tem 3601 x 3601 amostras int16 big-endian, a linha 0
# é a borda NORTE e a coluna 0 é a borda OESTE. O nome é o canto sudoeste.

from __future__ import annotations

import gzip
import logging
import os
import shutil
import threading
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Dict, Tuple

import httpx
import numpy as np

from backend.config import settings
from backend.exceptions import DEMProcessingError

logger = logging.getLogger("irricontrol")

TILE_URL = "https://elevation-tiles-prod.s3.amazonaws.com/skadi/{folder}/{name}.hgt.gz"
VOID_VALUE = -32768
# Tamanhos válidos de um .hgt: 1" (3601) ou 3" (1201).
_VALID_SIDES = {3601 * 3601 * 2: 3601, 1201 * 1201 * 2: 1201}
# Quantos tiles ficam abertos ao mesmo tempo (memmap não ocupa RAM de verdade,
# mas limita os arquivos abertos).
_MAX_OPEN_TILES = 8
_DOWNLOAD_TIMEOUT = 90.0

_open_tiles: "OrderedDict[Tuple[int, int], np.memmap]" = OrderedDict()
_open_lock = threading.Lock()
_tile_locks: Dict[Tuple[int, int], threading.Lock] = {}
_tile_locks_guard = threading.Lock()


def tiles_dir() -> Path:
    return settings.ARQUIVOS_DIR_PATH / "dem_cache" / "tiles"


def tile_name(lat_i: int, lon_i: int) -> str:
    """Nome Skadi do tile cujo canto sudoeste é (lat_i, lon_i). Ex.: (-22, -48) -> 'S22W048'."""
    ns = "N" if lat_i >= 0 else "S"
    ew = "E" if lon_i >= 0 else "W"
    return f"{ns}{abs(lat_i):02d}{ew}{abs(lon_i):03d}"


def _lock_for(key: Tuple[int, int]) -> threading.Lock:
    with _tile_locks_guard:
        lock = _tile_locks.get(key)
        if lock is None:
            lock = _tile_locks[key] = threading.Lock()
        return lock


def _download_tile(lat_i: int, lon_i: int, dest: Path) -> None:
    name = tile_name(lat_i, lon_i)
    url = TILE_URL.format(folder=name[:3], name=name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_gz = dest.with_name(f"{name}.{uuid.uuid4().hex}.gz.part")
    tmp_hgt = dest.with_name(f"{name}.{uuid.uuid4().hex}.hgt.part")
    logger.info("(DEM) Baixando tile de relevo %s ...", name)
    try:
        with httpx.Client(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code == 404:
                    raise DEMProcessingError(f"Não há dados de relevo para a região ({name}).")
                resp.raise_for_status()
                with open(tmp_gz, "wb") as f:
                    for chunk in resp.iter_bytes(1024 * 256):
                        f.write(chunk)
        with gzip.open(tmp_gz, "rb") as src, open(tmp_hgt, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        if tmp_hgt.stat().st_size not in _VALID_SIDES:
            raise DEMProcessingError(f"Tile de relevo {name} veio com tamanho inesperado.")
        # Troca atômica: outro processo/thread nunca enxerga um arquivo pela metade.
        os.replace(tmp_hgt, dest)
        logger.info("(DEM) Tile %s salvo em %s", name, dest)
    except DEMProcessingError:
        raise
    except (httpx.HTTPError, OSError, EOFError) as e:
        logger.error("(DEM) Falha ao baixar/descompactar o tile %s: %s", name, e)
        raise DEMProcessingError(f"Falha ao baixar o relevo da região ({name}): {e}")
    finally:
        tmp_gz.unlink(missing_ok=True)
        tmp_hgt.unlink(missing_ok=True)


def _get_tile(lat_i: int, lon_i: int) -> np.memmap:
    """Devolve o tile aberto (baixando na 1ª vez). Síncrono: rode no threadpool."""
    key = (lat_i, lon_i)
    with _open_lock:
        tile = _open_tiles.get(key)
        if tile is not None:
            _open_tiles.move_to_end(key)
            return tile

    path = tiles_dir() / f"{tile_name(lat_i, lon_i)}.hgt"
    with _lock_for(key):
        if not path.is_file() or path.stat().st_size not in _VALID_SIDES:
            _download_tile(lat_i, lon_i, path)
        side = _VALID_SIDES[path.stat().st_size]
        tile = np.memmap(path, dtype=">i2", mode="r", shape=(side, side))

    with _open_lock:
        _open_tiles[key] = tile
        _open_tiles.move_to_end(key)
        while len(_open_tiles) > _MAX_OPEN_TILES:
            _open_tiles.popitem(last=False)
    return tile


def sample(lats, lons, bilinear: bool = True) -> np.ndarray:
    """
    Elevação (m) do terreno em cada (lat, lon). Aceita arrays de qualquer
    formato (o resultado tem o mesmo formato) e pontos espalhados por vários
    tiles. Pontos sem dado voltam como NaN.
    """
    lats_arr = np.asarray(lats, dtype=np.float64)
    lons_arr = np.asarray(lons, dtype=np.float64)
    if lats_arr.shape != lons_arr.shape:
        raise ValueError("lats e lons precisam ter o mesmo formato.")
    out = np.full(lats_arr.shape, np.nan, dtype=np.float64)
    if lats_arr.size == 0:
        return out
    if not (np.all(np.isfinite(lats_arr)) and np.all(np.isfinite(lons_arr))):
        raise DEMProcessingError("Coordenadas inválidas para leitura do relevo.")

    flat_lat = lats_arr.ravel()
    flat_lon = lons_arr.ravel()
    flat_out = out.ravel()
    lat_i = np.floor(flat_lat).astype(np.int64)
    lon_i = np.floor(flat_lon).astype(np.int64)
    # Pontos exatamente na borda norte/leste do mundo dos tiles ficam no tile de dentro.
    lat_i = np.clip(lat_i, -90, 89)
    lon_i = np.clip(lon_i, -180, 179)

    for la, lo in {(int(a), int(b)) for a, b in zip(lat_i.tolist(), lon_i.tolist())}:
        sel = (lat_i == la) & (lon_i == lo)
        tile = _get_tile(la, lo)
        n = tile.shape[0] - 1
        row = (la + 1 - flat_lat[sel]) * n
        col = (flat_lon[sel] - lo) * n
        row = np.clip(row, 0, n)
        col = np.clip(col, 0, n)

        if not bilinear:
            vals = tile[np.rint(row).astype(np.int64), np.rint(col).astype(np.int64)].astype(np.float64)
            vals[vals == VOID_VALUE] = np.nan
            flat_out[sel] = vals
            continue

        r0 = np.floor(row).astype(np.int64)
        c0 = np.floor(col).astype(np.int64)
        r1 = np.minimum(r0 + 1, n)
        c1 = np.minimum(c0 + 1, n)
        fr = row - r0
        fc = col - c0
        corners = np.stack([tile[r0, c0], tile[r0, c1], tile[r1, c0], tile[r1, c1]]).astype(np.float64)
        weights = np.stack([(1 - fr) * (1 - fc), (1 - fr) * fc, fr * (1 - fc), fr * fc])
        valid = corners != VOID_VALUE
        weights = np.where(valid, weights, 0.0)
        corners = np.where(valid, corners, 0.0)
        wsum = weights.sum(axis=0)
        with np.errstate(invalid="ignore", divide="ignore"):
            vals = (corners * weights).sum(axis=0) / wsum
        # Peso zero com algum canto válido (ponto exatamente em cima de um vazio):
        # usa a média dos cantos válidos.
        need_mean = (wsum <= 0) & valid.any(axis=0)
        if need_mean.any():
            cnt = valid.sum(axis=0)
            vals = np.where(need_mean, corners.sum(axis=0) / np.maximum(cnt, 1), vals)
        vals = np.where(valid.any(axis=0), vals, np.nan)
        flat_out[sel] = vals

    return flat_out.reshape(lats_arr.shape)


def grid(south: float, west: float, north: float, east: float, max_cells: int = 4_000_000):
    """
    Recorte do relevo em grade regular de 1 arco-segundo.
    Devolve (elev[linhas, colunas], lats[linhas] de norte p/ sul, lons[colunas] de oeste p/ leste).
    """
    if south > north:
        south, north = north, south
    if west > east:
        west, east = east, west
    step = 1.0 / 3600.0
    n_rows = int(round((north - south) / step)) + 1
    n_cols = int(round((east - west) / step)) + 1
    if n_rows < 2 or n_cols < 2:
        raise DEMProcessingError("Área de busca pequena demais para analisar o relevo.")
    if n_rows * n_cols > max_cells:
        raise DEMProcessingError("Área de busca grande demais para analisar o relevo.")
    lats = north - np.arange(n_rows) * step
    lons = west + np.arange(n_cols) * step
    lon_grid, lat_grid = np.meshgrid(lons, lats)
    elev = sample(lat_grid, lon_grid, bilinear=False).astype(np.float32)
    return elev, lats, lons
