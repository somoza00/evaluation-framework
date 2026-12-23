"""Shutdown do lifespan: fecha o cliente Redis compartilhado e descarta o engine.

Sem este fechamento os dois pools só eram liberados quando o processo morria;
em qualquer ciclo de vida por app (testes com lifespan, reload do uvicorn)
sobrava recurso de rede órfão.
"""

from __future__ import annotations

import asyncio
from typing import Self

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.main as app_main


class _FakeSession:
    """Session context manager mínimo: o lifespan só abre e descarta."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


async def test_lifespan_closes_redis_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No shutdown (após cancelar as tasks), Redis é fechado e o engine descartado."""
    calls: list[str] = []

    async def _fake_sweep() -> None:
        await asyncio.sleep(3600)

    async def _fake_worker() -> None:
        await asyncio.sleep(3600)

    async def _noop_recover(_session: AsyncSession) -> None:
        return None

    async def _fake_close_redis() -> None:
        calls.append("redis")

    class _FakeEngine:
        async def dispose(self) -> None:
            calls.append("engine")

    monkeypatch.setattr(app_main, "orphan_sweep_loop", _fake_sweep)
    monkeypatch.setattr(app_main, "run_worker_loop", _fake_worker)
    monkeypatch.setattr(app_main, "AsyncSessionLocal", _FakeSession)
    monkeypatch.setattr(app_main, "_recover_orphaned_runs", _noop_recover)
    monkeypatch.setattr(app_main, "close_redis", _fake_close_redis)
    monkeypatch.setattr(app_main, "engine", _FakeEngine())
    # "production" pula o create_all (que usaria o engine real).
    monkeypatch.setattr(app_main.settings, "APP_ENV", "production")

    async with app_main.lifespan(app_main.app):
        await asyncio.sleep(0)

    assert calls == ["redis", "engine"]
