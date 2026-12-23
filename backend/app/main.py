"""Entrypoint da aplicação FastAPI do evaluation-framework."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.datasets import router as datasets_router
from app.api.v1.evaluations import router as evaluations_router
from app.api.v1.results import router as results_router
from app.core.body_limit import MaxBodySizeMiddleware
from app.core.config import settings
from app.core.database import AsyncSessionLocal, Base, engine
from app.core.logging import RequestContextMiddleware, configure_logging
from app.core.security import close_redis, rate_limit, require_api_key
from app.core.time import utcnow_naive
from app.models.evaluation import EvaluationResult, EvaluationRun, RunStatus
from app.services.worker import run_worker_loop

configure_logging()
logger = logging.getLogger("app")

_is_production = settings.APP_ENV == "production"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Cria tabelas em dev (create_all) e recupera runs órfãs.

    Em produção o schema deve vir do `alembic upgrade head` no entrypoint
    do container, não do create_all (ver Dockerfile).
    """
    if settings.APP_ENV != "production":
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as session:
        await _recover_orphaned_runs(session)
    background_tasks: list[asyncio.Task[None]] = []
    # O sweep de órfãs NÃO depende de RUN_WORKER_ENABLED: ele cuida de runs
    # RUNNING interrompidas, enquanto o worker reivindica runs PENDING. Antes o
    # sweep periódico só subia junto com o worker; desligar o worker (opção
    # documentada para ambientes que não querem o loop) parava também o sweep —
    # e uma run interrompida pouco antes do restart ficava RUNNING para sempre,
    # contradizendo o comportamento documentado de ORPHAN_SWEEP_INTERVAL_SECONDS.
    background_tasks.append(asyncio.create_task(orphan_sweep_loop()))
    if settings.RUN_WORKER_ENABLED:
        # Rede de segurança: reivindica runs PENDING presas (dispatch perdido).
        background_tasks.append(asyncio.create_task(run_worker_loop()))
    try:
        yield
    finally:
        for task in background_tasks:
            task.cancel()
        for task in background_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # Recursos de rede do processo: o cliente Redis do rate limit (lazy,
        # global em `core/security.py`) e o pool do engine. Sem este fechamento
        # eles só eram liberados quando o processo morresse — em qualquer ciclo
        # de vida por app (testes com lifespan, reload do uvicorn) sobrava pool
        # órfão; e o `aclose()` também evita reutilizar cliente já fechado.
        await close_redis()
        await engine.dispose()


app = FastAPI(
    lifespan=lifespan,
    title="Evaluation Framework",
    version="0.1.0",
    description="LLM response quality evaluation framework",
    # /docs e /openapi.json expõem o shape completo da API (facilita
    # reconhecimento por um atacante); sem valor em produção, onde não há
    # usuário navegando o Swagger UI manualmente.
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)

app.add_middleware(MaxBodySizeMiddleware, max_bytes=settings.MAX_REQUEST_BODY_BYTES)
app.add_middleware(RequestContextMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-API-Key"],
)

# Prefixo /v1 aplicado aqui (os routers não o carregam) — mantém o contrato
# /v1 da API validado na Fase 4 (frontend faz proxy de /v1). Auth (X-API-Key)
# e rate limit são aplicados a todas as rotas /v1 aqui, centralizados.
_v1_dependencies = [Depends(require_api_key), Depends(rate_limit)]
app.include_router(datasets_router, prefix="/v1", dependencies=_v1_dependencies)
app.include_router(evaluations_router, prefix="/v1", dependencies=_v1_dependencies)
app.include_router(results_router, prefix="/v1", dependencies=_v1_dependencies)


@app.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Expõe as métricas do runner no formato de scrape do Prometheus.

    Fica FORA de `/v1` de propósito: é o Prometheus (scraper de infra) quem
    chama, não o cliente da API — mesma decisão do `/health`. Só há contadores
    agregados (desfecho de runs, resultados com/sem nota, duração), nenhum dado
    de dataset ou de usuário: o que vaza aqui já é público em `/health`.

    Antes disto o eval não tinha métrica nenhuma: "quantas runs falharam na
    última hora" só respondia abrindo a UI ou o banco.
    """
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Teto do `SELECT 1` do `/health`. O engine é criado sem `connect_timeout`, e um
# Postgres que aceita a conexão TCP e depois não responde (conexão meio-aberta
# depois de troca de rede/VPN, host suspenso, NAT expirando sessão ociosa, disco
# cheio com o backend travado) deixa `connect()`/`execute()` pendurados — não
# falham, não respondem. Sem teto, cada probe do orquestrador (healthcheck do
# Dockerfile/compose, liveness do Cloud Run) ficava presa segurando uma conexão
# do pool; com o pool cheio (5 + 10 de overflow) a API inteira para de atender,
# inclusive as rotas que não têm nada a ver com saúde. Com o teto, o caso vira
# 503 "banco indisponível" em segundos e o pool se recupera quando o banco
# voltar. É o mesmo remédio do `/health/ready` do myown-llm-gateway
# (DB_HEALTHCHECK_TIMEOUT_SECONDS).
HEALTHCHECK_DB_TIMEOUT_SECONDS = 2.0


async def _probe_database() -> None:
    """Abre uma conexão e roda a query trivial usada pelo `/health`."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


@app.get("/health")
async def health() -> dict[str, str]:
    """Health check real: falha (503) se o banco não responder.

    Antes retornava {"status": "ok"} sem tocar no banco — um Postgres
    morto ainda passava no healthcheck do orquestrador. O detalhe da
    exceção vai só pro log em produção — devolver o texto cru pra um
    prober anônimo vaza detalhe interno (driver, host) sem necessidade.

    O probe é limitado por `HEALTHCHECK_DB_TIMEOUT_SECONDS`: banco que não
    responde conta como indisponível (503) em vez de pendurar a rota.
    """
    try:
        await asyncio.wait_for(_probe_database(), HEALTHCHECK_DB_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        logger.error("health check timed out after %.1fs", HEALTHCHECK_DB_TIMEOUT_SECONDS)
        detail = (
            "banco indisponível"
            if _is_production
            else f"banco indisponível: sem resposta em {HEALTHCHECK_DB_TIMEOUT_SECONDS:.0f}s"
        )
        raise HTTPException(status_code=503, detail=detail) from exc
    except Exception as exc:
        logger.error("health check failed: %s", exc)
        detail = "banco indisponível" if _is_production else f"banco indisponível: {exc}"
        raise HTTPException(status_code=503, detail=detail) from exc
    return {"status": "ok"}


async def _recover_orphaned_runs(session: AsyncSession) -> None:
    """Marca como FAILED runs presas em RUNNING num restart do processo.

    O runner roda via BackgroundTasks in-process: se o processo morre no
    meio de uma run, ela fica presa em RUNNING para sempre (nada nunca
    mais atualiza o status). Resultados já persistidos (commit por sample,
    ver runner.py) não são perdidos — só a run é marcada como falha.

    A janela de idade (`ORPHANED_RUN_MAX_AGE_SECONDS`) preserva runs
    recém-criadas: num deploy rolling, a instância nova não deve marcar
    como FAILED uma run ainda ativa na instância antiga. É um heurístico,
    não um lease — sem heartbeat/dono na linha, a corrida não some.

    O sinal de vida é a ÚLTIMA ATIVIDADE, não a criação: o runner grava um
    resultado por sample (commit por sample), então uma run que ainda trabalha
    tem resultado recente. Antes a condição era só `created_at < cutoff`, e uma
    run LONGA e saudável (500 samples, RUN_CONCURRENCY=5, modelos lentos — passa
    fácil dos 300s default) era marcada FAILED pelo sweep periódico no meio da
    execução: a API/UI mostravam falha em algo que estava rodando, e o
    `failure_reason` mentia se o processo morresse depois.
    """
    cutoff = utcnow_naive() - timedelta(seconds=settings.ORPHANED_RUN_MAX_AGE_SECONDS)
    # max(created_at) dos resultados da run; NULL = ainda não gravou nenhuma sample.
    last_activity = (
        select(func.max(EvaluationResult.created_at))
        .where(EvaluationResult.run_id == EvaluationRun.id)
        .correlate(EvaluationRun)
        .scalar_subquery()
    )
    await session.execute(
        update(EvaluationRun)
        .where(EvaluationRun.status == RunStatus.RUNNING)
        # Criada há mais de uma janela (não atrapalha deploy rolling)...
        .where(EvaluationRun.created_at < cutoff)
        # ...E sem sinal de vida dentro da janela (sem resultados, ou último já velho).
        .where(or_(last_activity.is_(None), last_activity < cutoff))
        .values(
            status=RunStatus.FAILED,
            finished_at=utcnow_naive(),
            # Diferencia "morreu no meio" de "dataset vazio"/"erro estrutural":
            # sem isto o usuário só via "failed" e o motivo ficava no log.
            failure_reason=(
                "execução interrompida: a run ficou em RUNNING depois que o "
                "processo que a executava terminou"
            ),
        )
    )
    await session.commit()


async def sweep_orphaned_runs_once() -> None:
    """Uma passada do sweep de órfãs, em sessão própria (uso do loop periódico)."""
    async with AsyncSessionLocal() as session:
        await _recover_orphaned_runs(session)


async def orphan_sweep_loop(interval_seconds: float | None = None) -> None:
    """Repete o sweep de órfãs enquanto o processo viver.

    O sweep do boot é uma passada só: uma run que estava RUNNING quando o
    processo caiu e cuja `created_at` é recente (menos de
    `ORPHANED_RUN_MAX_AGE_SECONDS` na hora do restart) é poupada para não
    atrapalhar deploy rolling — mas nunca era revisitada, porque o worker só
    reivindica PENDING. Ela ficava RUNNING para sempre. Repetindo a passada, a
    janela de idade deixa de ser um "buraco": passado o tempo, a run é marcada
    FAILED com o motivo.

    Falha de banco não pode derrubar o loop (senão o sweep morre no primeiro
    blip do Postgres e o processo segue achando que está varrendo).
    """
    interval = (
        settings.ORPHAN_SWEEP_INTERVAL_SECONDS if interval_seconds is None else interval_seconds
    )
    while True:
        await asyncio.sleep(interval)
        try:
            await sweep_orphaned_runs_once()
        except Exception:
            logger.exception("orphan_sweep_failed")
