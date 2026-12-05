# backend/services/cleanup_service.py
# Periodically removes old per-job directories (backend/arquivos/<job_id> and
# backend/static/imagens/<job_id>) so disk usage doesn't grow forever.

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from pathlib import Path

from fastapi.concurrency import run_in_threadpool

from backend.config import settings
from backend.services import tile_cache

logger = logging.getLogger("irricontrol")

# Job directories are named after a UUID4. Anything else under
# ARQUIVOS_DIR_PATH / IMAGENS_DIR_PATH (e.g. "cache", "reports") is
# structural and must never be auto-deleted.
_JOB_DIR_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _newest_mtime(path: Path) -> float:
    """Returns the most recent modification time among a directory's files."""
    newest = path.stat().st_mtime
    for sub in path.rglob("*"):
        try:
            newest = max(newest, sub.stat().st_mtime)
        except OSError:
            continue
    return newest


def _cleanup_job_dirs_sync(base_dir: Path, max_age_seconds: float) -> int:
    if not base_dir.is_dir():
        return 0

    now = time.time()
    removed = 0
    for entry in base_dir.iterdir():
        if not entry.is_dir() or not _JOB_DIR_PATTERN.match(entry.name):
            continue
        try:
            if now - _newest_mtime(entry) > max_age_seconds:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError as e:
            logger.warning("  -> Failed to inspect/remove job dir %s: %s", entry, e)
    return removed


async def cleanup_old_jobs() -> None:
    """Removes job directories older than settings.JOB_RETENTION_DAYS."""
    max_age_seconds = settings.JOB_RETENTION_DAYS * 24 * 3600
    total_removed = await run_in_threadpool(
        lambda: sum(
            _cleanup_job_dirs_sync(base_dir, max_age_seconds)
            for base_dir in (settings.ARQUIVOS_DIR_PATH, settings.IMAGENS_DIR_PATH)
        )
    )
    if total_removed:
        logger.info(
            "Job cleanup: removed %d job dir(s) older than %d day(s).",
            total_removed,
            settings.JOB_RETENTION_DAYS,
        )


async def trim_tile_cache() -> None:
    """Applies the size/age limits of the satellite tile cache."""
    removed = await run_in_threadpool(tile_cache.trim)
    if removed:
        logger.info("Tile cache cleanup: removed %d tile(s).", removed)


def _remove_old_files_sync(base_dir: Path, max_age_seconds: float) -> int:
    """Apaga arquivos (recursivo) mais antigos que max_age_seconds; mantém as pastas."""
    if not base_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for path in base_dir.rglob("*"):
        try:
            if path.is_file() and now - path.stat().st_mtime > max_age_seconds:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError as e:
            logger.warning("  -> Failed to remove %s: %s", path, e)
    return removed


async def trim_caches() -> None:
    """
    Caches de simulação e elevação (entradas sem uso) e sobras de relatórios.
    Antes só as pastas de job e os tiles tinham limpeza: o resto crescia
    para sempre no disco do servidor.
    """
    sim_age = settings.SIM_CACHE_MAX_AGE_DAYS * 24 * 3600
    reports_age = settings.REPORTS_MAX_AGE_HOURS * 3600
    removed = await run_in_threadpool(
        lambda: _remove_old_files_sync(settings.SIMULATIONS_CACHE_PATH, sim_age)
        + _remove_old_files_sync(settings.ELEVATION_CACHE_PATH, sim_age)
        + _remove_old_files_sync(settings.ARQUIVOS_DIR_PATH / "reports", reports_age)
    )
    if removed:
        logger.info("Cache cleanup: removed %d old file(s).", removed)


async def run_periodic_cleanup() -> None:
    """Background loop: cleans up on startup, then on a fixed interval."""
    interval_seconds = settings.JOB_CLEANUP_INTERVAL_HOURS * 3600
    while True:
        for task in (cleanup_old_jobs, trim_tile_cache, trim_caches):
            try:
                await task()
            except Exception as e:
                logger.error("Cleanup step %s failed: %s", task.__name__, e, exc_info=True)
        await asyncio.sleep(interval_seconds)
