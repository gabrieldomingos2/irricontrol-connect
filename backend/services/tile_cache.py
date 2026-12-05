# backend/services/tile_cache.py
# Cache em disco dos tiles de satélite servidos pelo proxy (routers/tiles.py),
# com teto de tamanho e idade máxima para não encher o disco do servidor.

from __future__ import annotations

import logging
import time
from pathlib import Path

from backend.config import settings

logger = logging.getLogger("irricontrol")

TILE_CACHE_DIR = settings.ARQUIVOS_DIR_PATH / "cache" / "tiles"

# Tamanho estimado do cache em bytes. None = ainda não medido (até a 1ª
# limpeza, que roda logo no startup). Entre duas limpezas ele é atualizado a
# cada gravação; passou do teto, o proxy para de gravar (o tile continua
# sendo servido, só não fica em disco).
_cache_size_bytes: int | None = None


def _max_bytes() -> int:
    return settings.TILE_CACHE_MAX_MB * 1024 * 1024


def tile_path(z: int, x: int, y: int) -> Path:
    return TILE_CACHE_DIR / str(z) / str(x) / f"{y}.jpg"


def has_room() -> bool:
    return _cache_size_bytes is None or _cache_size_bytes < _max_bytes()


def read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def write(path: Path, content: bytes) -> None:
    global _cache_size_bytes
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if _cache_size_bytes is not None:
            _cache_size_bytes += len(content)
    except OSError as e:
        logger.warning("Failed to cache tile %s: %s", path, e)


def trim() -> int:
    """
    Remove tiles mais velhos que TILE_CACHE_MAX_AGE_DAYS e, se o total ainda
    passar de TILE_CACHE_MAX_MB, os mais antigos até ficar em 80% do teto
    (folga para não aparar a cada limpeza). Devolve quantos arquivos removeu.
    Síncrono: rodar em thread (ver cleanup_service).
    """
    global _cache_size_bytes
    if not TILE_CACHE_DIR.is_dir():
        _cache_size_bytes = 0
        return 0

    max_age = settings.TILE_CACHE_MAX_AGE_DAYS * 24 * 3600
    now = time.time()
    removed = 0
    entries: list[tuple[float, int, Path]] = []
    for path in TILE_CACHE_DIR.rglob("*.jpg"):
        try:
            st = path.stat()
        except OSError:
            continue
        if now - st.st_mtime > max_age:
            path.unlink(missing_ok=True)
            removed += 1
        else:
            entries.append((st.st_mtime, st.st_size, path))

    total = sum(size for _, size, _ in entries)
    if total > _max_bytes():
        entries.sort()  # mais antigos primeiro
        target = _max_bytes() * 0.8
        for _, size, path in entries:
            if total <= target:
                break
            path.unlink(missing_ok=True)
            total -= size
            removed += 1

    _cache_size_bytes = total
    return removed
