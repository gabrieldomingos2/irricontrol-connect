from __future__ import annotations

import asyncio
import secrets
from typing import Any, Dict, Set

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from backend.config import settings
from backend.routers.validators import client_ip as _client_ip
from backend.services import access_log
from .deps import require_auth
from .security import create_access_token

router = APIRouter(prefix="/auth", tags=["Auth"])

# Referência às tarefas de geolocalização soltas (sem isso o GC pode
# descartá-las no meio, já que ninguém mais as aguarda).
_geo_tasks: Set[asyncio.Task] = set()


def _geolocate_later(ip: str) -> None:
    task = asyncio.get_running_loop().create_task(access_log.ensure_ip_location(ip))
    _geo_tasks.add(task)
    task.add_done_callback(_geo_tasks.discard)


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


@router.post("/login", response_model=LoginResponse)
async def login(payload: LoginRequest, request: Request) -> LoginResponse:
    ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "")

    # SQLite é síncrono: roda fora do event loop.
    if await run_in_threadpool(access_log.is_rate_limited, ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Muitas tentativas de login. Tente novamente em alguns minutos.",
            headers={"Retry-After": str(access_log.LOGIN_RATE_LIMIT_WINDOW_MINUTES * 60)},
        )

    # compare_digest com str dá TypeError (500) se tiver acento/ç ("joão",
    # "senha€"): compara em bytes UTF-8, que aceita qualquer caractere.
    user_ok = secrets.compare_digest(payload.username.encode("utf-8"), settings.AUTH_ADMIN_USER.encode("utf-8"))
    pass_ok = secrets.compare_digest(payload.password.encode("utf-8"), settings.AUTH_ADMIN_PASSWORD.encode("utf-8"))
    success = user_ok and pass_ok

    await run_in_threadpool(
        access_log.record_login, ip=ip, user_agent=user_agent, username=payload.username, success=success
    )
    # BackgroundTasks é descartado quando a rota levanta HTTPException: as
    # tentativas FALHAS (as que mais interessam) nunca eram geolocalizadas.
    _geolocate_later(ip)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuário ou senha inválidos.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = create_access_token(
        subject=payload.username,
        secret=settings.AUTH_JWT_SECRET,
        expires_minutes=settings.AUTH_JWT_EXPIRES_MIN,
    )
    return LoginResponse(access_token=token)


@router.get("/access-stats")
async def access_stats(_payload: dict = Depends(require_auth)) -> Dict[str, Any]:
    """Resumo dos acessos registrados (requer token válido)."""
    return await run_in_threadpool(access_log.get_stats)
