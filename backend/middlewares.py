from __future__ import annotations

import logging
import re
from typing import Any
from uuid import uuid4

from starlette.types import Scope, Receive, Send

from backend.logging_config import set_job_id, clear_job_id, set_user, clear_user

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

logger = logging.getLogger("irricontrol")

# Rotas "barulhentas": um mapa aberto pede dezenas de tiles e cada um gravava
# duas linhas no log em disco (85% do arquivo de log era isso). Para elas só
# erro (status >= 400) é registrado.
_QUIET_PATH_PARTS = ("/tiles/", "/health")


def _is_quiet(path: str) -> bool:
    return any(part in path for part in _QUIET_PATH_PARTS)


def _user_from_scope(scope: Scope) -> str | None:
    """Usuário gravado pelo require_auth (request.state.user). Só existe DEPOIS que a rota rodou."""
    state = scope.get("state")
    user = state.get("user") if isinstance(state, dict) else getattr(state, "user", None)
    return str(user) if user else None


# Maior corpo de requisição aceito. O maior caso legítimo é o upload de KMZ
# (50 MB, ver routers/kmz.py) mais o overhead do multipart. Sem isso o
# servidor gravava o corpo INTEIRO em arquivo temporário antes de a rota
# conseguir recusar o tamanho.
MAX_REQUEST_BODY_BYTES = 60 * 1024 * 1024


class BodySizeLimitMiddleware:
    """Recusa (413) requisições cujo Content-Length passa do limite, antes de ler o corpo."""

    def __init__(self, app: Any, max_bytes: int = MAX_REQUEST_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http":
            for key, value in scope.get("headers", []):
                if key == b"content-length":
                    try:
                        too_big = int(value) > self.max_bytes
                    except ValueError:
                        too_big = False
                    if too_big:
                        body = b'{"detail":"Arquivo ou requisicao grande demais."}'
                        await send({
                            "type": "http.response.start",
                            "status": 413,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()),
                            ],
                        })
                        await send({"type": "http.response.body", "body": body})
                        return
                    break
        await self.app(scope, receive, send)


class RequestContextMiddleware:
    """
    Middleware ASGI:
    - Extrai/gera X-Request-ID por request.
    - Injeta em contextvars (job_id, user) para logs correlacionados.
    - Adiciona X-Request-ID na resposta.
    - (Opcional) seta 'user' se scope['state'].user foi populado por autenticação.
    - Funciona apenas para requests HTTP (ignora websockets e lifespan).
    """

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            # Não é HTTP (ex.: websocket/lifespan) → segue reto
            await self.app(scope, receive, send)
            return

        # Extrai headers da conexão
        try:
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
        except Exception:
            headers = {}

        # Só aceita o id do cliente se for curto e "limpo": ele vai para todos
        # os logs e para o header da resposta (valor gigante/estranho poluía
        # o log e podia quebrar o encode latin-1 do header).
        req_id_in = headers.get("x-request-id") or ""
        req_id: str = req_id_in if _REQUEST_ID_RE.fullmatch(req_id_in) else str(uuid4())
        set_job_id(req_id)

        method: str = scope.get("method", "-")
        path: str = scope.get("path", "-")
        status_code: int | None = None
        quiet = _is_quiet(path)

        async def send_wrapper(message: dict[str, Any]):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message.get("status", None)
                # Garante X-Request-ID na resposta (sem sobrescrever)
                hdrs = list(message.get("headers") or [])
                hdrs.append((b"x-request-id", req_id.encode("latin-1")))
                message["headers"] = hdrs
            return await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
            # O usuário só é conhecido depois da autenticação da rota (antes
            # era lido ANTES e o log saía sempre com user=-).
            user_identifier = _user_from_scope(scope)
            if user_identifier:
                set_user(user_identifier)
            if not quiet or (status_code is not None and status_code >= 400):
                logger.info(
                    "%s %s -> %s (req_id=%s user=%s)",
                    method,
                    path,
                    status_code if status_code is not None else "-",
                    req_id,
                    user_identifier or "-",
                )
        except Exception as exc:
            logger.exception(
                "Unhandled exception on %s %s: %s (req_id=%s user=%s)",
                method,
                path,
                exc,
                req_id,
                _user_from_scope(scope) or "-",
            )
            raise
        finally:
            # Garante que contexto não vaza para outros requests
            clear_user()
            clear_job_id()
