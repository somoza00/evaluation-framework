"""Testes do logging estruturado: redação de credenciais em mensagem e traceback."""

from __future__ import annotations

import json
import logging
import sys
import uuid

from app.core import logging as app_logging
from app.core.logging import SecretRedactionFilter, _JsonFormatter


def test_redaction_strips_known_secret_from_message() -> None:
    record = logging.LogRecord(
        name="app.services.judge_llm",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="falha ao chamar gateway com a chave sk-segredo-0001",
        args=(),
        exc_info=None,
    )

    SecretRedactionFilter(["sk-segredo-0001"]).filter(record)

    assert "sk-segredo-0001" not in record.msg
    assert "***" in record.msg


def test_redaction_is_noop_without_secret() -> None:
    record = logging.LogRecord(
        name="app",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="run concluída",
        args=(),
        exc_info=None,
    )

    assert SecretRedactionFilter(["sk-segredo-0001"]).filter(record) is True
    assert record.msg == "run concluída"


def test_redaction_covers_traceback_and_formatter_output() -> None:
    """`logger.exception` não pode vazar a chave pelo traceback."""
    secret = "gw-segredo-0002"
    try:
        raise ValueError(f"401 Unauthorized: {secret}")
    except ValueError:
        exc_info = sys.exc_info()

    record = logging.LogRecord(
        name="app.worker",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="falhou",
        args=(),
        exc_info=exc_info,
    )
    assert SecretRedactionFilter([secret]).filter(record) is True

    formatted = _JsonFormatter().format(record)
    assert secret not in formatted
    assert "***" in formatted
    assert "ValueError" in json.loads(formatted)["exc_info"]


def test_redaction_covers_preexisting_exc_text() -> None:
    secret = "api-key-0003"
    record = logging.LogRecord(
        name="app",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="falhou",
        args=(),
        exc_info=None,
    )
    record.exc_text = f"Traceback (most recent call last):\nValueError: {secret}"

    SecretRedactionFilter([secret]).filter(record)

    assert secret not in _JsonFormatter().format(record)


def test_known_secrets_includes_gateway_and_api_keys(monkeypatch) -> None:
    monkeypatch.setattr(app_logging.settings, "API_KEY", "api-key-1")
    monkeypatch.setattr(app_logging.settings, "GATEWAY_API_KEY", "gw-key-1")
    monkeypatch.setattr(app_logging.settings, "JUDGE_API_KEY", "judge-key-1")

    secrets = app_logging._known_secrets()

    assert "api-key-1" in secrets
    assert "gw-key-1" in secrets
    assert "judge-key-1" in secrets
    assert "" not in secrets


def test_known_secrets_skips_unset_judge_key(monkeypatch) -> None:
    monkeypatch.setattr(app_logging.settings, "API_KEY", None)
    monkeypatch.setattr(app_logging.settings, "GATEWAY_API_KEY", "gw-key-2")
    monkeypatch.setattr(app_logging.settings, "JUDGE_API_KEY", None)

    assert app_logging._known_secrets() == ["gw-key-2"]


# --- X-Request-ID: o header vem do cliente e vai para log e resposta ---


async def test_request_id_header_is_echoed_when_valid(client) -> None:
    """Id utilizável do cliente é preservado (correlação ponta a ponta)."""
    resp = await client.get("/metrics", headers={"X-Request-ID": "req-abc_123:test"})
    assert resp.status_code == 200
    assert resp.headers["X-Request-ID"] == "req-abc_123:test"


async def test_oversized_request_id_is_replaced_by_a_generated_one(client) -> None:
    """Id gigante (KB de header) não vira mensagem de log nem header de resposta."""
    resp = await client.get("/metrics", headers={"X-Request-ID": "x" * 400})
    assert resp.status_code == 200
    returned = resp.headers["X-Request-ID"]
    assert returned != "x" * 400
    uuid.UUID(returned)


async def test_request_id_with_forbidden_chars_is_replaced(client) -> None:
    """Espaço/`;`/caractere fora do alfabeto: gera um id novo em vez de ecoar."""
    for raw in ("abc def; drop", "id#1", "a" * 129):
        resp = await client.get("/metrics", headers={"X-Request-ID": raw})
        assert resp.status_code == 200
        returned = resp.headers["X-Request-ID"]
        assert returned != raw
        uuid.UUID(returned)
