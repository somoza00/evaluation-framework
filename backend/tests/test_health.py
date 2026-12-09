"""Testes do `/health`: o probe do banco é LIMITADO no tempo.

O healthcheck do Dockerfile/compose e o liveness do Cloud Run batem em /health.
Se a query de saúde pudesse pendurar (Postgres que aceita a conexão e não
responde), cada probe seguraria uma conexão do pool até a API inteira parar —
por isso o probe tem teto (`HEALTHCHECK_DB_TIMEOUT_SECONDS`). Aqui o probe é
substituído por um que nunca retorna: o teste falha se a rota esperar por ele.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import HTTPException

import app.main as main_module


async def test_health_fails_fast_when_database_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Banco que não responde vira 503 no teto, não pendura a rota."""

    async def _hung_probe() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(main_module, "_probe_database", _hung_probe)
    monkeypatch.setattr(main_module, "HEALTHCHECK_DB_TIMEOUT_SECONDS", 0.05)

    started = time.monotonic()
    with pytest.raises(HTTPException) as excinfo:
        await main_module.health()
    elapsed = time.monotonic() - started

    assert excinfo.value.status_code == 503
    # Prova de que o teto funcionou: sem ele, o teste levaria os 3600s do sleep.
    assert elapsed < 2.0


async def test_health_ok_when_probe_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Banco respondendo: /health continua 200 `{"status": "ok"}`."""

    async def _ok_probe() -> None:
        return None

    monkeypatch.setattr(main_module, "_probe_database", _ok_probe)

    assert await main_module.health() == {"status": "ok"}


async def test_health_probe_failure_keeps_503_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falha de banco (não timeout) continua 503, não 500."""

    async def _failing_probe() -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(main_module, "_probe_database", _failing_probe)

    with pytest.raises(HTTPException) as excinfo:
        await main_module.health()
    assert excinfo.value.status_code == 503
    assert "banco indisponível" in str(excinfo.value.detail)
