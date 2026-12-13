"""Reivindicação de runs PENDING pelo worker durável (rede de segurança).

`claim_next_pending` é a peça que impede uma run de ficar PENDING para sempre
quando o processo morre entre o `202` e o `BackgroundTasks` — mas não tinha
nenhum teste. E é também a peça que impede o oposto: duas execuções da MESMA run
(worker + BackgroundTasks, ou duas réplicas). Cada execução duplicada é dinheiro
real: cada sample é chamada duas vezes no modelo avaliado e no judge.

A garantia vem do `UPDATE ... WHERE status = PENDING` com `rowcount == 1`: o
`SELECT` sozinho não basta (dois processos podem ler o mesmo id). Os testes
abaixo percorrem exatamente esses dois lados — reivindicar o que ficou preso e
NÃO reivindicar o que já é de outro, ou o que é novo demais para ser órfão.
"""

import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utcnow_naive
from app.models.dataset import Dataset
from app.models.evaluation import EvaluationRun, JudgeType, RunStatus
from app.services.worker import claim_next_pending

_MIN_AGE = 30


async def _make_run(
    db_session: AsyncSession,
    *,
    age_seconds: int = 600,
    status: RunStatus = RunStatus.PENDING,
) -> EvaluationRun:
    """Cria uma run com `created_at` no passado (o worker só olha runs "velhas")."""
    dataset = Dataset(name=f"ds-{uuid.uuid4().hex[:8]}")
    db_session.add(dataset)
    await db_session.flush()
    run = EvaluationRun(
        dataset_id=dataset.id,
        model="modelo-avaliado",
        judge_type=JudgeType.DETERMINISTIC,
        status=status,
        created_at=utcnow_naive() - timedelta(seconds=age_seconds),
    )
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)
    return run


async def test_claim_reivindica_run_pending_antiga(db_session: AsyncSession) -> None:
    """Run PENDING acima de `min_age` é reivindicada e vira RUNNING."""
    run = await _make_run(db_session)

    claimed = await claim_next_pending(db_session, min_age_seconds=_MIN_AGE)

    assert claimed == run.id
    await db_session.refresh(run)
    assert run.status == RunStatus.RUNNING


async def test_claim_ignora_run_recem_criada(db_session: AsyncSession) -> None:
    """Run nova não é reivindicada: quem cuida dela é o dispatch do próprio request.

    `RUN_WORKER_MIN_AGE_SECONDS` existe para o worker não competir com o
    `BackgroundTasks` que já começou a rodar a run no mesmo instante.
    """
    run = await _make_run(db_session, age_seconds=5)

    assert await claim_next_pending(db_session, min_age_seconds=_MIN_AGE) is None
    await db_session.refresh(run)
    assert run.status == RunStatus.PENDING


async def test_claim_nao_rouba_run_em_execucao(db_session: AsyncSession) -> None:
    """Run já RUNNING não é reivindicada (seria execução dupla, com custo dobrado)."""
    run = await _make_run(db_session, status=RunStatus.RUNNING)

    assert await claim_next_pending(db_session, min_age_seconds=_MIN_AGE) is None
    await db_session.refresh(run)
    assert run.status == RunStatus.RUNNING


async def test_segundo_worker_nao_reivindica_a_mesma_run(db_session: AsyncSession) -> None:
    """Duas reivindicações seguidas devolvem a run uma única vez (single-flight).

    É o cenário de duas réplicas acordando no mesmo poll: o `UPDATE` condicional
    (`WHERE status = PENDING`) é o que faz a segunda devolver `rowcount == 0`.
    """
    run = await _make_run(db_session)

    primeiro = await claim_next_pending(db_session, min_age_seconds=_MIN_AGE)
    segundo = await claim_next_pending(db_session, min_age_seconds=_MIN_AGE)

    assert primeiro == run.id
    assert segundo is None


async def test_claim_pega_a_run_mais_antiga_primeiro(db_session: AsyncSession) -> None:
    """A fila é FIFO por `created_at`: a mais antiga presa é reivindicada primeiro."""
    antiga = await _make_run(db_session, age_seconds=900)
    recente = await _make_run(db_session, age_seconds=600)

    primeira = await claim_next_pending(db_session, min_age_seconds=_MIN_AGE)
    segunda = await claim_next_pending(db_session, min_age_seconds=_MIN_AGE)

    assert primeira == antiga.id
    assert segunda == recente.id
