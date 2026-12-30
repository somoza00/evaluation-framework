"""Logging estruturado (JSON) + request-id por request, sem dependências novas.

Antes: só o log padrão do uvicorn, sem request-id nem duração — impossível
correlacionar linhas de um mesmo request ou medir latência a partir dos logs.
"""

import json
import logging
import re
import sys
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.config import settings

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# O `X-Request-ID` vem do cliente e vai para toda linha de log do request, para o
# header de resposta e para o `extra_fields`/JSON. Aceito como veio, um valor
# livre (dezenas de KB, espaço, `;`, caractere de controle) infla cada log
# daquela requisição e suja o campo; o mesmo teto/alfabeto já é usado no
# myown-llm-gateway e no study-memory-agent (`_safe_request_id`), onde o valor
# fora do padrão é simplesmente substituído por um id novo.
_MAX_REQUEST_ID_LENGTH = 128
_REQUEST_ID_RE = re.compile(rf"^[A-Za-z0-9._:@+/-]{{1,{_MAX_REQUEST_ID_LENGTH}}}$")


def _safe_request_id(raw: str | None) -> str:
    """Devolve o `X-Request-ID` do cliente se for utilizável; senão gera um novo.

    "Utilizável" = até 128 caracteres de `[A-Za-z0-9._:@+/-]` (o alfabeto que ids
    de correlação — UUID, W3C traceparent curto, hash — de fato usam).
    """
    if raw is not None and _REQUEST_ID_RE.fullmatch(raw):
        return raw
    return str(uuid.uuid4())


access_logger = logging.getLogger("app.access")


class SecretRedactionFilter(logging.Filter):
    """Redige valores conhecidos de credencial (mensagem e traceback).

    O eval fala com o gateway usando `GATEWAY_API_KEY`/`JUDGE_API_KEY` e
    protege a própria API com `API_KEY`. Um erro de biblioteca (httpx, SDK)
    pode ecoar essas chaves no texto da exceção; sem redação a linha JSON — e
    o traceback de `logger.exception` — sairia com o segredo inteiro no log.
    """

    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self._secrets = [secret for secret in secrets if secret]

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if any(secret in msg for secret in self._secrets):
            record.msg = self._redact(msg)
            record.args = ()
        # O traceback também pode carregar o segredo: formatamos aqui,
        # redigimos e desligamos `exc_info` para o formatter usar o
        # `exc_text` já sanitizado (mesmo mecanismo do study-memory-agent).
        if record.exc_info:
            record.exc_text = self._redact(
                "".join(traceback.format_exception(*record.exc_info))
            )
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self._redact(record.exc_text)
        return True


def _known_secrets() -> list[str]:
    """Credenciais configuradas no Settings que precisam sair redigidas do log."""
    candidates = [settings.API_KEY, settings.GATEWAY_API_KEY, settings.JUDGE_API_KEY]
    # Deduplica preservando a ordem; descarta vazios.
    return list(dict.fromkeys(secret for secret in candidates if secret))


class _JsonFormatter(logging.Formatter):
    """Formata cada log record como uma linha JSON (request_id + campos extra)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", request_id_var.get()),
        }
        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exc_info"] = record.exc_text
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging() -> None:
    """Configura o root logger para emitir JSON estruturado em stdout."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    handler.addFilter(SecretRedactionFilter(_known_secrets()))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Gera/propaga um request-id e loga método, path, status e duração."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = _safe_request_id(request.headers.get("x-request-id"))
        token = request_id_var.set(request_id)
        start = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            duration_ms = round((time.monotonic() - start) * 1000, 2)
            access_logger.exception(
                "request failed",
                extra={
                    "extra_fields": {
                        "request_id": request_id,
                        "method": request.method,
                        "path": request.url.path,
                        "duration_ms": duration_ms,
                    }
                },
            )
            raise
        finally:
            request_id_var.reset(token)

        duration_ms = round((time.monotonic() - start) * 1000, 2)
        access_logger.info(
            "request",
            extra={
                "extra_fields": {
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": duration_ms,
                }
            },
        )
        response.headers["X-Request-ID"] = request_id
        return response
