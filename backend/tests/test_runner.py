"""Testes de integração do EvaluationRunner: caminho feliz E2E e resiliência.

Antes desta suite, o runner só era exercitado via mock total (test_evaluations.py)
e o caminho PENDING -> RUNNING -> DONE nunca era percorrido de verdade.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.dataset import Dataset, Sample
from app.models.evaluation import EvaluationResult, EvaluationRun, JudgeType, RunStatus
from app.services.runner import EvaluationRunner


def _fake_settings(**overrides: object) -> SimpleNamespace:
    """Settings mínimo só para o __init__ do runner (não usa banco)."""
    base: dict[str, object] = {
        "GATEWAY_URL": "http://gateway",
        "GATEWAY_API_KEY": "model-key",
        "JUDGE_API_KEY": None,
        "JUDGE_MODEL": "judge",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove o backoff real do retry para os testes rodarem instantâneos."""

    async def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr("app.services.http_retry.asyncio.sleep", _noop)


async def _make_run(
    db_session: AsyncSession, judge_type: JudgeType, n_samples: int = 3
) -> EvaluationRun:
    dataset = Dataset(name="ds-runner")
    db_session.add(dataset)
    await db_session.flush()
    for i in range(n_samples):
        db_session.add(
            Sample(dataset_id=dataset.id, input=f"pergunta {i}", expected_output=f"resposta {i}")
        )
    run = EvaluationRun(dataset_id=dataset.id, model="m", judge_type=judge_type)
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)
    return run


async def test_run_deterministic_end_to_end(db_session: AsyncSession) -> None:
    """POST /evaluations até DONE (com chamada real ao gateway mockado)."""
    run = await _make_run(db_session, JudgeType.DETERMINISTIC)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "resposta 0"}}]})

    runner = EvaluationRunner(db_session, settings)
    runner.llm_judge.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    try:
        await runner.run(run.id)
    finally:
        await runner.close()

    await db_session.refresh(run)
    assert run.status == RunStatus.DONE
    assert run.finished_at is not None

    results = (
        await db_session.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
    ).scalars().all()
    assert len(results) == 3
    assert all(r.score_overall is not None for r in results)


async def test_run_empty_dataset_marks_failed(db_session: AsyncSession) -> None:
    """Run sobre dataset sem samples vira FAILED (não DONE com 0 resultados).

    O caminho antigo marcava DONE com progress 0.0 sem nada avaliado — parecia
    "avaliou e não deu nada", em vez de sinalizar que o dataset precisa de samples.
    """
    run = await _make_run(db_session, JudgeType.DETERMINISTIC, n_samples=0)

    runner = EvaluationRunner(db_session, settings)
    runner.llm_judge.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500)  # se chamado, é bug
        ),
        base_url="http://test",
    )
    try:
        await runner.run(run.id)
    finally:
        await runner.close()

    await db_session.refresh(run)
    assert run.status == RunStatus.FAILED
    assert run.finished_at is not None
    # O motivo fica registrado: "failed" sozinho não dizia se foi dataset
    # vazio, erro estrutural ou processo morto no meio.
    assert run.failure_reason is not None
    assert "sem samples" in run.failure_reason

    results = (
        await db_session.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
    ).scalars().all()
    assert len(results) == 0


async def test_run_isolates_single_sample_failure(db_session: AsyncSession) -> None:
    """Erro ao chamar o modelo numa sample não derruba a run inteira (era FAILED total)."""
    run = await _make_run(db_session, JudgeType.DETERMINISTIC, n_samples=2)

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"]
        if prompt == "pergunta 0":
            return httpx.Response(500)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    runner = EvaluationRunner(db_session, settings)
    runner.llm_judge.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    try:
        await runner.run(run.id)
    finally:
        await runner.close()

    await db_session.refresh(run)
    assert run.status == RunStatus.DONE  # não FAILED — a outra sample foi processada

    results = (
        await db_session.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
    ).scalars().all()
    assert len(results) == 2
    failed = [r for r in results if r.actual_output == ""]
    ok = [r for r in results if r.actual_output == "ok"]
    assert len(failed) == 1
    assert "erro ao chamar o modelo avaliado" in (failed[0].judge_reasoning or "")
    assert len(ok) == 1


async def test_run_model_malformed_json_isolates_sample(db_session: AsyncSession) -> None:
    """Gateway 200 com corpo não-JSON vira erro POR sample; a run NÃO vira FAILED."""
    run = await _make_run(db_session, JudgeType.DETERMINISTIC, n_samples=1)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"nao-e-json", headers={"content-type": "application/json"}
        )

    runner = EvaluationRunner(db_session, settings)
    runner.llm_judge.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    try:
        await runner.run(run.id)
    finally:
        await runner.close()

    await db_session.refresh(run)
    assert run.status == RunStatus.DONE  # não FAILED

    results = (
        await db_session.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
    ).scalars().all()
    assert len(results) == 1
    assert results[0].actual_output == ""
    assert "erro ao chamar o modelo avaliado" in (results[0].judge_reasoning or "")


async def test_run_model_null_content_is_not_scored_as_text(
    db_session: AsyncSession,
) -> None:
    """`content: null` (só tool_call / resposta vazia) não pode virar a string "None".

    Antes, `str(None)` fazia o judge avaliar o texto literal "None" e gravar um
    score fabricado; agora a sample registra a falha (actual_output vazio +
    motivo) e a run continua DONE, como nos demais erros de modelo.
    """
    run = await _make_run(db_session, JudgeType.DETERMINISTIC, n_samples=1)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{"id": "call_1", "type": "function"}],
                        }
                    }
                ]
            },
        )

    runner = EvaluationRunner(db_session, settings)
    runner.llm_judge.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    try:
        await runner.run(run.id)
    finally:
        await runner.close()

    await db_session.refresh(run)
    assert run.status == RunStatus.DONE

    results = (
        await db_session.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
    ).scalars().all()
    assert len(results) == 1
    assert results[0].actual_output == ""
    assert "None" not in results[0].actual_output
    assert "sem content textual" in (results[0].judge_reasoning or "")
    # Sem resposta do modelo não há o que pontuar: nada de score fabricado.
    assert results[0].score_overall is None


async def test_run_model_blank_content_is_not_scored_as_text(
    db_session: AsyncSession,
) -> None:
    """Content só com espaços idem: nada a avaliar, sem score fabricado."""
    run = await _make_run(db_session, JudgeType.DETERMINISTIC, n_samples=1)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]})

    runner = EvaluationRunner(db_session, settings)
    runner.llm_judge.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    try:
        await runner.run(run.id)
    finally:
        await runner.close()

    results = (
        await db_session.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
    ).scalars().all()
    assert len(results) == 1
    assert results[0].actual_output == ""
    assert results[0].score_overall is None


async def test_run_llm_judge_failure_records_none_score(db_session: AsyncSession) -> None:
    """Judge LLM fora do ar: resultado grava score_overall=None, run ainda DONE."""
    run = await _make_run(db_session, JudgeType.LLM, n_samples=1)

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if len(body["messages"]) == 1:
            # chamada ao modelo avaliado: sucesso
            return httpx.Response(200, json={"choices": [{"message": {"content": "resposta"}}]})
        # chamada ao judge (system + user): gateway fora do ar
        return httpx.Response(500)

    runner = EvaluationRunner(db_session, settings)
    runner.llm_judge.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    try:
        await runner.run(run.id)
    finally:
        await runner.close()

    await db_session.refresh(run)
    assert run.status == RunStatus.DONE

    results = (
        await db_session.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
    ).scalars().all()
    assert len(results) == 1
    assert results[0].score_overall is None
    assert "erro ao avaliar via LLM" in (results[0].judge_reasoning or "")


async def test_judge_uses_separate_key_when_configured() -> None:
    """Com JUDGE_API_KEY definida, o judge usa a própria chave (não a do modelo)."""
    runner = EvaluationRunner(
        session=AsyncMock(), settings=_fake_settings(JUDGE_API_KEY="judge-key")  # type: ignore[arg-type]
    )
    try:
        assert runner.llm_judge.api_key == "judge-key"
    finally:
        await runner.close()


async def test_judge_falls_back_to_model_key_when_unset() -> None:
    """Sem JUDGE_API_KEY, o judge usa a mesma de GATEWAY_API_KEY (retrocompat)."""
    runner = EvaluationRunner(
        session=AsyncMock(), settings=_fake_settings(JUDGE_API_KEY=None)  # type: ignore[arg-type]
    )
    try:
        assert runner.llm_judge.api_key == "model-key"
    finally:
        await runner.close()



async def test_run_awaits_in_flight_samples_before_propagating_failure(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antes de `run()` levantar, as samples em voo são canceladas E esperadas.

    `task.cancel()` só entrega o `CancelledError` no próximo `await` da task: sem
    esperar, `run()` retornava com a chamada ao provedor ainda em voo e
    `runner.close()` fechava o `httpx.AsyncClient` embaixo dela ("Cannot send a
    request, as the client has been closed" na task descartada, mascarando o
    erro real).
    """
    import asyncio

    run = await _make_run(db_session, JudgeType.DETERMINISTIC, n_samples=2)
    runner = EvaluationRunner(db_session, settings)
    slow_started = asyncio.Event()
    gathered_in_flight: list[bool] = []
    real_gather = asyncio.gather

    def spy_gather(*aws: object, **kwargs: object) -> object:
        """Registra se as tasks ainda estavam em voo no momento do `gather`."""
        tasks = [task for task in aws if isinstance(task, asyncio.Future)]
        gathered_in_flight.extend(task.done() for task in tasks)
        return real_gather(*aws, **kwargs)  # type: ignore[arg-type]

    async def fake_call(model: str, prompt: str) -> str:
        if prompt == "pergunta 1":
            slow_started.set()
            # Nunca resolve: fica "em voo" até ser cancelada. (Não usar
            # `asyncio.sleep`: a fixture `no_sleep` desta suite troca
            # `asyncio.sleep` por um no-op e a task terminaria antes.)
            await asyncio.Future()
        # A outra sample falha estruturalmente, mas só depois que a lenta começou.
        await slow_started.wait()
        raise RuntimeError("falha estrutural com sample em voo")

    monkeypatch.setattr(runner, "_call_model", fake_call)
    monkeypatch.setattr(asyncio, "gather", spy_gather)
    try:
        with pytest.raises(RuntimeError):
            await runner.run(run.id)
    finally:
        await runner.close()

    await db_session.refresh(run)
    assert run.status == RunStatus.FAILED
    # O runner ESPEROU a task cancelada: ela chegou ao `gather` ainda viva — sem
    # o `gather` o `run()` saía daqui com a chamada ao modelo em voo.
    assert gathered_in_flight == [False]


async def test_run_persiste_resultados_parciais_quando_falha_no_meio(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persistência é POR SAMPLE: o que já terminou sobrevive a uma falha estrutural.

    Regressão: um `asyncio.gather` esperava TODAS as samples para só então
    commitar, então uma run de 500 samples que morresse no meio (ou uma falha
    estrutural numa sample) descartava todo o trabalho já concluído — o
    contrário do "não perde tudo se o processo morrer no meio" documentado.
    """
    import asyncio

    run = await _make_run(db_session, JudgeType.DETERMINISTIC, n_samples=3)
    runner = EvaluationRunner(db_session, settings)
    real_call = runner._call_model
    two_commits = asyncio.Event()

    async def flaky_call(model: str, prompt: str) -> str:
        if prompt == "pergunta 2":
            # Só falha DEPOIS que dois resultados já foram commitados, para o
            # teste não depender de timing: é exatamente o caso "morreu no meio".
            await two_commits.wait()
            raise RuntimeError("falha estrutural no meio da run")
        return await real_call(model, prompt)

    real_commit = db_session.commit
    commits: list[int] = []

    async def counting_commit() -> None:
        await real_commit()
        commits.append(1)
        if len(commits) >= 2:
            two_commits.set()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(runner, "_call_model", flaky_call)
    monkeypatch.setattr(db_session, "commit", counting_commit)
    runner.llm_judge.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    try:
        with pytest.raises(RuntimeError):
            await runner.run(run.id)
    finally:
        await runner.close()

    await db_session.refresh(run)
    assert run.status == RunStatus.FAILED
    # A causa estrutural vai para a API (antes só existia no log do servidor).
    assert run.failure_reason is not None
    assert "falha estrutural no meio da run" in run.failure_reason

    results = (
        await db_session.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
    ).scalars().all()
    # As duas samples que concluíram antes da falha foram persistidas — antes
    # desta mudança a lista saía vazia (tudo era descartado).
    assert len(results) == 2
    assert all(r.actual_output == "ok" for r in results)
