"""Endpoints de avaliações: criação (background), listagem e detalhe de runs."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_session
from app.core.time import utcnow_naive
from app.models.dataset import Dataset, Sample
from app.models.evaluation import (
    EvaluationResult,
    EvaluationRun,
    JudgeType,
    RunStatus,
)
from app.services.runner import EvaluationRunner

router = APIRouter(prefix="/evaluations", tags=["evaluations"])

_DEFAULT_PAGE_SIZE = 50
_MAX_PAGE_SIZE = 200


class EvaluationCreate(BaseModel):
    """Body do POST /v1/evaluations."""

    dataset_id: uuid.UUID
    model: str = Field(min_length=1, max_length=255)
    judge_type: JudgeType

    @field_validator("model")
    @classmethod
    def _model_not_blank(cls, value: str) -> str:
        """`model` é a identidade da run (é o valor enviado ao gateway); vazio ou
        só-espaços cria uma run que falha em TODA sample — rejeita (422) em vez
        de consumir a resposta 202 e um ciclo do runner. 255 = largura da coluna."""
        stripped = value.strip()
        if not stripped:
            raise ValueError("model não pode ser vazio")
        return stripped


class RunResponse(BaseModel):
    """Resposta de run (progress preenchido manualmente)."""

    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    dataset_id: uuid.UUID
    model: str
    judge_type: JudgeType
    status: RunStatus
    created_at: datetime
    finished_at: datetime | None
    progress: float = 0.0  # 0.0–1.0
    # Só preenchido quando status=failed: diz se foi dataset vazio, erro
    # estrutural ou processo morto no meio (ver runner.py e main.py).
    failure_reason: str | None = None


def _progress(status: RunStatus, samples_count: int, results_count: int) -> float:
    """Progresso da run (0.0–1.0).

    Uma run DONE avaliou TODAS as samples que existiam no momento dela (uma por
    sample, inclusive erro) — logo é sempre 1.0. Sem isto, adicionar samples ao
    dataset depois fazia uma run concluída "regredir" para < 1.0 (a barra do
    frontend voltava de verde para azul), porque `samples_count` é contado ao vivo.
    """
    if status == RunStatus.DONE:
        return 1.0
    if samples_count == 0:
        return 0.0
    return min(1.0, results_count / samples_count)


async def _run_background(run_id: uuid.UUID) -> None:
    """Executa a run em background com sessão própria (a do request já fechou)."""
    async with AsyncSessionLocal() as session:
        runner = EvaluationRunner(session, settings)
        try:
            await runner.run(run_id)
        finally:
            # Sem isso, o httpx.AsyncClient do LLMJudge vaza uma conexão
            # a cada run (confirmado com ResourceWarning em teste E2E).
            await runner.close()


@router.post("", status_code=202, response_model=RunResponse)
async def create_evaluation(
    payload: EvaluationCreate,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> RunResponse:
    """Cria uma EvaluationRun (status=PENDING) e dispara o runner em background."""
    dataset = await session.get(Dataset, payload.dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="dataset não encontrado")

    run = EvaluationRun(
        dataset_id=payload.dataset_id,
        model=payload.model,
        judge_type=payload.judge_type,
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)

    background_tasks.add_task(_run_background, run.id)
    return RunResponse(
        id=run.id,
        dataset_id=run.dataset_id,
        model=run.model,
        judge_type=run.judge_type,
        status=run.status,
        created_at=run.created_at,
        finished_at=run.finished_at,
        failure_reason=run.failure_reason,
        progress=0.0,
    )


@router.get("", response_model=list[RunResponse])
async def list_evaluations(
    limit: Annotated[int, Query(ge=1, le=_MAX_PAGE_SIZE)] = _DEFAULT_PAGE_SIZE,
    offset: Annotated[int, Query(ge=0)] = 0,
    status_filter: Annotated[
        RunStatus | None, Query(alias="status", description="Filtra runs por status.")
    ] = None,
    model: Annotated[str | None, Query(description="Filtra runs por modelo exato.")] = None,
    dataset_id: Annotated[
        uuid.UUID | None, Query(description="Filtra runs por dataset.")
    ] = None,
    judge_type: Annotated[
        JudgeType | None, Query(description="Filtra runs por tipo de juiz.")
    ] = None,
    session: AsyncSession = Depends(get_session),
) -> list[RunResponse]:
    """Lista runs com progresso (results_count / samples_count), paginado.

    `status` (opcional) filtra por pending/running/done/failed; `model`
    (opcional) por modelo exato; `dataset_id` (opcional) por dataset;
    `judge_type` (opcional) por tipo de juiz (deterministic/llm/both).
    """
    samples_sq = (
        select(func.count(Sample.id))
        .where(Sample.dataset_id == EvaluationRun.dataset_id)
        .correlate(EvaluationRun)
        .scalar_subquery()
    )
    results_sq = (
        select(func.count(EvaluationResult.id))
        .where(EvaluationResult.run_id == EvaluationRun.id)
        .correlate(EvaluationRun)
        .scalar_subquery()
    )
    stmt = (
        select(
            EvaluationRun,
            samples_sq.label("samples_count"),
            results_sq.label("results_count"),
        )
        .order_by(EvaluationRun.created_at.desc(), EvaluationRun.id.desc())
        .limit(limit)
        .offset(offset)
    )
    if status_filter is not None:
        stmt = stmt.where(EvaluationRun.status == status_filter)
    if model is not None:
        stmt = stmt.where(EvaluationRun.model == model)
    if dataset_id is not None:
        stmt = stmt.where(EvaluationRun.dataset_id == dataset_id)
    if judge_type is not None:
        stmt = stmt.where(EvaluationRun.judge_type == judge_type)
    rows = (await session.execute(stmt)).all()
    return [
        RunResponse(
            id=run.id,
            dataset_id=run.dataset_id,
            model=run.model,
            judge_type=run.judge_type,
            status=run.status,
            created_at=run.created_at,
            finished_at=run.finished_at,
            failure_reason=run.failure_reason,
            progress=_progress(run.status, samples, results),
        )
        for run, samples, results in rows
    ]


@router.post("/{run_id}/retry", status_code=202, response_model=RunResponse)
async def retry_evaluation(
    run_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> RunResponse:
    """Re-dispara uma run que falhou (ou ficou presa em PENDING).

    Limpa os resultados parciais e volta a run para PENDING antes de reagendar o
    runner — sem isso, reprocessar as mesmas samples violaria a unique constraint
    `(run_id, sample_id)`. 404 se não existir; 409 se a run estiver RUNNING (já há
    um runner trabalhando nela: um retry duplicaria o trabalho) e 409 se a run
    estiver DONE: uma run concluída não tem "resultados parciais" — re-dispará-la
    apagava as notas já calculadas (destrutivo sem aviso) quando o caminho para
    reavaliar é criar uma nova avaliação.
    """
    run = await session.get(EvaluationRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run não encontrada")
    if run.status == RunStatus.RUNNING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="run em execução; aguarde terminar antes de tentar de novo",
        )
    if run.status == RunStatus.DONE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "run já concluída: o retry apagaria os resultados dela; "
                "crie uma nova avaliação para reavaliar"
            ),
        )

    await session.execute(delete(EvaluationResult).where(EvaluationResult.run_id == run_id))
    run.status = RunStatus.PENDING
    run.finished_at = None
    # O motivo da falha anterior descreve uma execução que foi descartada: sem
    # limpar, uma run re-enfileirada (e ainda PENDING) apareceria na API com o
    # erro da tentativa antiga.
    run.failure_reason = None
    # Re-enfileirar AGORA: `created_at` é o relógio que o worker durável usa
    # para a janela de `RUN_WORKER_MIN_AGE_SECONDS`. Sem isto, uma run que
    # falhou há mais de `min_age` segundos voltava a PENDING com o `created_at`
    # antigo e ficava elegível ao worker no MESMO instante em que o
    # `BackgroundTasks` começa a rodá-la — dois runners na mesma run (cada
    # sample chamada duas vezes no modelo/judge, e conflito na unique
    # `(run_id, sample_id)`, que derruba a run para FAILED).
    run.created_at = utcnow_naive()
    await session.commit()
    await session.refresh(run)

    background_tasks.add_task(_run_background, run.id)
    return RunResponse(
        id=run.id,
        dataset_id=run.dataset_id,
        model=run.model,
        judge_type=run.judge_type,
        status=run.status,
        created_at=run.created_at,
        finished_at=run.finished_at,
        failure_reason=run.failure_reason,
        progress=0.0,
    )


@router.get("/{run_id}", response_model=RunResponse)
async def get_evaluation(
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> RunResponse:
    """Retorna uma run específica com progresso detalhado."""
    run = await session.get(EvaluationRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run não encontrada")

    samples = await session.scalar(
        select(func.count(Sample.id)).where(Sample.dataset_id == run.dataset_id)
    )
    results = await session.scalar(
        select(func.count(EvaluationResult.id)).where(EvaluationResult.run_id == run.id)
    )
    return RunResponse(
        id=run.id,
        dataset_id=run.dataset_id,
        model=run.model,
        judge_type=run.judge_type,
        status=run.status,
        created_at=run.created_at,
        finished_at=run.finished_at,
        failure_reason=run.failure_reason,
        progress=_progress(run.status, samples or 0, results or 0),
    )


@router.delete("/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_evaluation(
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Remove uma run e seus resultados (cascade manual — FK sem CASCADE).

    404 se não existir; **409 se a run estiver RUNNING**: apagar a linha no meio
    da execução deixava o runner (BackgroundTasks ou worker) escrevendo resultados
    para uma run que não existe mais — o INSERT estourava a FK, o `except`
    estrutural tentava marcar FAILED numa linha apagada (UPDATE em 0 linhas) e as
    chamadas ao modelo/judge continuavam até falhar, sem ninguém para ver o
    desfecho. `retry` já recusa RUNNING pelo mesmo motivo; o delete não.
    Terminar (done/failed) antes de remover é o caminho seguro.
    """
    run = await session.get(EvaluationRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run não encontrada")
    if run.status == RunStatus.RUNNING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="run em execução; aguarde terminar (ou falhar) antes de remover",
        )
    await session.execute(delete(EvaluationResult).where(EvaluationResult.run_id == run_id))
    await session.delete(run)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
