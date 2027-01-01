"""Testes dos endpoints de evaluations (runner mockado, sem HTTP real)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient

import app.api.v1.evaluations as evaluations_module
from app.core.time import utcnow_naive
from app.models.evaluation import EvaluationResult, EvaluationRun, JudgeType, RunStatus


@pytest.fixture
def mock_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Substitui o background runner para evitar gateway/banco reais."""

    async def fake_run(run_id: uuid.UUID) -> None:
        """No-op: a run fica em PENDING (sem chamadas externas)."""

    monkeypatch.setattr(evaluations_module, "_run_background", fake_run)


async def _create_dataset(client: AsyncClient) -> str:
    response = await client.post("/v1/datasets", json={"name": "ds-teste", "description": ""})
    assert response.status_code == 201
    return str(response.json()["id"])


async def test_create_evaluation(client: AsyncClient, mock_runner: None) -> None:
    """POST /v1/evaluations retorna 202 com status=pending."""
    dataset_id = await _create_dataset(client)
    response = await client.post(
        "/v1/evaluations",
        json={
            "dataset_id": dataset_id,
            "model": "deepseek/deepseek-chat",
            "judge_type": "llm",
        },
    )
    assert response.status_code == 202
    data = response.json()
    assert data["status"] == "pending"
    assert data["progress"] == 0.0


async def test_list_evaluations(client: AsyncClient, mock_runner: None) -> None:
    """GET /v1/evaluations retorna lista com a run criada."""
    dataset_id = await _create_dataset(client)
    await client.post(
        "/v1/evaluations",
        json={"dataset_id": dataset_id, "model": "m", "judge_type": "deterministic"},
    )

    response = await client.get("/v1/evaluations")
    assert response.status_code == 200
    runs = response.json()
    assert len(runs) == 1
    assert runs[0]["status"] == "pending"
    assert runs[0]["progress"] == 0.0


async def test_get_evaluation_status(client: AsyncClient, mock_runner: None) -> None:
    """GET /v1/evaluations/{id} retorna progresso."""
    dataset_id = await _create_dataset(client)
    created = await client.post(
        "/v1/evaluations",
        json={"dataset_id": dataset_id, "model": "m", "judge_type": "llm"},
    )
    run_id = created.json()["id"]

    response = await client.get(f"/v1/evaluations/{run_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == run_id
    assert data["status"] == "pending"
    assert data["progress"] == 0.0


async def test_get_results_pagination_shape(client: AsyncClient, mock_runner: None) -> None:
    """GET /v1/results/{run_id} retorna shape paginado (total/limit/offset/count)."""
    dataset_id = await _create_dataset(client)
    created = await client.post(
        "/v1/evaluations",
        json={"dataset_id": dataset_id, "model": "m", "judge_type": "deterministic"},
    )
    run_id = created.json()["id"]

    response = await client.get(
        f"/v1/results/{run_id}", params={"limit": 10, "offset": 0}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["run_id"] == run_id
    assert body["total"] == 0
    assert body["count"] == 0
    assert body["limit"] == 10
    assert body["offset"] == 0
    assert body["results"] == []
    assert body["averages"]["score_overall"] is None


async def test_get_results_invalid_limit_422(client: AsyncClient, mock_runner: None) -> None:
    """limit acima do teto é rejeitado (422)."""
    dataset_id = await _create_dataset(client)
    created = await client.post(
        "/v1/evaluations",
        json={"dataset_id": dataset_id, "model": "m", "judge_type": "deterministic"},
    )
    run_id = created.json()["id"]

    response = await client.get(f"/v1/results/{run_id}", params={"limit": 9999})
    assert response.status_code == 422


async def test_delete_evaluation_removes_run(client: AsyncClient, mock_runner: None) -> None:
    """DELETE /v1/evaluations/{id} remove a run."""
    dataset_id = await _create_dataset(client)
    created = await client.post(
        "/v1/evaluations",
        json={"dataset_id": dataset_id, "model": "m", "judge_type": "deterministic"},
    )
    run_id = created.json()["id"]

    resp = await client.delete(f"/v1/evaluations/{run_id}")
    assert resp.status_code == 204

    listing = (await client.get("/v1/evaluations")).json()
    assert all(r["id"] != run_id for r in listing)


async def test_delete_evaluation_404_when_missing(client: AsyncClient, mock_runner: None) -> None:
    """DELETE /v1/evaluations/{id_inexistente} retorna 404."""
    response = await client.delete(f"/v1/evaluations/{uuid.uuid4()}")
    assert response.status_code == 404


async def test_delete_evaluation_409_when_running(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """Run RUNNING não sai: apagar a linha deixaria o runner escrevendo nela.

    Sem a guarda, o DELETE devolvia 204 e o runner seguia chamando modelo/judge;
    o INSERT do resultado estourava a FK (run inexistente) e o `except`
    estrutural tentava marcar FAILED numa linha que já não existia. `retry` já
    recusa RUNNING; o delete passa a recusar também.
    """
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    rid = uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=rid, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC, status=RunStatus.RUNNING,
        )
    )
    await db_session.commit()

    resp = await client.delete(f"/v1/evaluations/{rid}")
    assert resp.status_code == 409
    assert "em execução" in resp.json()["detail"]

    # A run continua existindo (nada foi apagado no meio).
    assert (await client.get(f"/v1/evaluations/{rid}")).status_code == 200


async def test_list_evaluations_stable_tiebreak(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """Mesmo created_at: desempate por id desc (ordem total p/ paginação estável)."""
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    ts = datetime(2026, 1, 1, tzinfo=UTC)
    low, high = uuid.UUID(int=1), uuid.UUID(int=2)
    for uid in (low, high):
        db_session.add(
            EvaluationRun(
                id=uid, dataset_id=uuid.UUID(ds), model="m",
                judge_type=JudgeType.DETERMINISTIC, created_at=ts,
            )
        )
    await db_session.commit()
    ids = [r["id"] for r in (await client.get("/v1/evaluations")).json()]
    assert ids == [str(high), str(low)]


async def test_list_evaluations_filters_by_status(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """`?status=done` retorna só as runs com esse status."""
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    done_id, failed_id = uuid.UUID(int=3), uuid.UUID(int=4)
    db_session.add(
        EvaluationRun(
            id=done_id, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC, status=RunStatus.DONE,
        )
    )
    db_session.add(
        EvaluationRun(
            id=failed_id, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC, status=RunStatus.FAILED,
        )
    )
    await db_session.commit()

    filtered = (await client.get("/v1/evaluations", params={"status": "done"})).json()
    assert [r["id"] for r in filtered] == [str(done_id)]

    all_runs = (await client.get("/v1/evaluations")).json()
    assert {r["id"] for r in all_runs} == {str(done_id), str(failed_id)}


async def test_list_evaluations_filters_by_model(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """`?model=` retorna só as runs daquele modelo; ausência do filtro devolve todas."""
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    ds_id = uuid.UUID(ds)
    a_id, b_id = uuid.UUID(int=5), uuid.UUID(int=6)
    db_session.add(
        EvaluationRun(
            id=a_id, dataset_id=ds_id, model="deepseek/deepseek-chat",
            judge_type=JudgeType.DETERMINISTIC,
        )
    )
    db_session.add(
        EvaluationRun(
            id=b_id, dataset_id=ds_id, model="openai/gpt-4o",
            judge_type=JudgeType.DETERMINISTIC,
        )
    )
    await db_session.commit()

    filtered = (
        await client.get("/v1/evaluations", params={"model": "deepseek/deepseek-chat"})
    ).json()
    assert [r["id"] for r in filtered] == [str(a_id)]

    all_runs = (await client.get("/v1/evaluations")).json()
    assert {r["id"] for r in all_runs} == {str(a_id), str(b_id)}


async def test_done_run_progress_stays_1_after_samples_added(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """Run DONE é sempre 100%: adicionar samples ao dataset depois não a faz regredir."""
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    sid = (
        await client.post(
            f"/v1/datasets/{ds}/samples", json=[{"input": "q0", "expected_output": "a0"}]
        )
    ).json()["ids"][0]
    rid = uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=rid, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC, status=RunStatus.DONE,
        )
    )
    db_session.add(
        EvaluationResult(
            run_id=rid, sample_id=uuid.UUID(sid), actual_output="x", score_overall=0.9
        )
    )
    await db_session.commit()

    # Novo sample DEPOIS de a run concluir: samples_count sobe, results_count não.
    await client.post(
        f"/v1/datasets/{ds}/samples", json=[{"input": "q1", "expected_output": "a1"}]
    )

    assert (await client.get(f"/v1/evaluations/{rid}")).json()["progress"] == 1.0
    listed = (await client.get("/v1/evaluations")).json()
    assert next(r for r in listed if r["id"] == str(rid))["progress"] == 1.0


async def test_create_evaluation_rejects_blank_model(
    client: AsyncClient, mock_runner: None
) -> None:
    """`model` vazio/só-espaços é rejeitado (422): criaria uma run que falha em toda sample."""
    dataset_id = await _create_dataset(client)
    for bad in ("", "   "):
        resp = await client.post(
            "/v1/evaluations",
            json={"dataset_id": dataset_id, "model": bad, "judge_type": "llm"},
        )
        assert resp.status_code == 422, resp.text


async def test_list_evaluations_filters_by_dataset_id(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """`?dataset_id=` retorna só as runs daquele dataset; sem o filtro, todas."""
    ds_a = (await client.post("/v1/datasets", json={"name": "a"})).json()["id"]
    ds_b = (await client.post("/v1/datasets", json={"name": "b"})).json()["id"]
    a_id, b_id = uuid.UUID(int=11), uuid.UUID(int=12)
    db_session.add(
        EvaluationRun(
            id=a_id, dataset_id=uuid.UUID(ds_a), model="m", judge_type=JudgeType.DETERMINISTIC
        )
    )
    db_session.add(
        EvaluationRun(
            id=b_id, dataset_id=uuid.UUID(ds_b), model="m", judge_type=JudgeType.DETERMINISTIC
        )
    )
    await db_session.commit()

    filtered = (await client.get("/v1/evaluations", params={"dataset_id": ds_a})).json()
    assert [r["id"] for r in filtered] == [str(a_id)]

    all_runs = (await client.get("/v1/evaluations")).json()
    assert {r["id"] for r in all_runs} == {str(a_id), str(b_id)}


# --- Retry de uma run (POST /v1/evaluations/{id}/retry) ---


async def test_retry_resets_run_clears_results_and_redispatches(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """Retry: limpa resultados parciais, volta a PENDING e reagenda o runner."""
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    sid = (
        await client.post(
            f"/v1/datasets/{ds}/samples", json=[{"input": "q", "expected_output": "a"}]
        )
    ).json()["ids"][0]
    rid = uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=rid, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC, status=RunStatus.FAILED,
            finished_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    db_session.add(
        EvaluationResult(
            run_id=rid, sample_id=uuid.UUID(sid), actual_output="x", score_overall=0.1
        )
    )
    await db_session.commit()

    resp = await client.post(f"/v1/evaluations/{rid}/retry")
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "pending"
    assert body["finished_at"] is None
    assert body["progress"] == 0.0

    assert (await client.get(f"/v1/evaluations/{rid}")).json()["status"] == "pending"
    assert (await client.get(f"/v1/results/{rid}")).json()["total"] == 0


async def test_retry_does_not_hand_the_run_to_the_worker(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """Run re-enfileirada pelo retry não é reivindicada pelo worker no mesmo instante.

    `created_at` é o relógio que o worker durável usa (`RUN_WORKER_MIN_AGE_SECONDS`)
    para não competir com o `BackgroundTasks` do request. Uma run FAILED antiga
    voltava a PENDING com o `created_at` antigo e ficava elegível na hora — dois
    runners na mesma run (chamadas duplicadas ao modelo/judge + conflito na
    unique `(run_id, sample_id)`).
    """
    from app.services.worker import claim_next_pending

    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    rid = uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=rid, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC, status=RunStatus.FAILED,
            # Falhou há 10 minutos: sem o retry atualizar `created_at`, a run
            # estaria "velha" o bastante para o worker.
            created_at=utcnow_naive() - timedelta(minutes=10),
        )
    )
    await db_session.commit()

    resp = await client.post(f"/v1/evaluations/{rid}/retry")
    assert resp.status_code == 202, resp.text
    assert resp.json()["status"] == "pending"

    # Com a janela de 30s do worker, a run recém-enfileirada não é dele.
    assert await claim_next_pending(db_session, min_age_seconds=30) is None


async def test_retry_409_when_running(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """Uma run RUNNING não pode ser re-disparada (duplicaria o trabalho)."""
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    rid = uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=rid, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC, status=RunStatus.RUNNING,
        )
    )
    await db_session.commit()

    resp = await client.post(f"/v1/evaluations/{rid}/retry")
    assert resp.status_code == 409


async def test_retry_404_when_missing(client: AsyncClient, mock_runner: None) -> None:
    resp = await client.post(f"/v1/evaluations/{uuid.uuid4()}/retry")
    assert resp.status_code == 404


async def test_retry_409_when_done_keeps_results(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """Run DONE não é re-disparada: o retry apagaria as notas já calculadas (409)."""
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    sid = (
        await client.post(
            f"/v1/datasets/{ds}/samples", json=[{"input": "q", "expected_output": "a"}]
        )
    ).json()["ids"][0]
    rid = uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=rid, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC, status=RunStatus.DONE,
            finished_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    db_session.add(
        EvaluationResult(
            run_id=rid, sample_id=uuid.UUID(sid), actual_output="x", score_overall=0.9
        )
    )
    await db_session.commit()

    resp = await client.post(f"/v1/evaluations/{rid}/retry")
    assert resp.status_code == 409
    # O resultado da run concluída continua lá e a run segue DONE.
    assert (await client.get(f"/v1/evaluations/{rid}")).json()["status"] == "done"
    assert (await client.get(f"/v1/results/{rid}")).json()["total"] == 1


async def test_list_evaluations_filters_by_judge_type(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """`?judge_type=` separa runs deterministicas das com LLM judge."""
    ds = (await client.post("/v1/datasets", json={"name": "ds"})).json()["id"]
    det_id, llm_id = uuid.uuid4(), uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=det_id, dataset_id=uuid.UUID(ds), model="m",
            judge_type=JudgeType.DETERMINISTIC,
        )
    )
    db_session.add(
        EvaluationRun(
            id=llm_id, dataset_id=uuid.UUID(ds), model="m", judge_type=JudgeType.LLM
        )
    )
    await db_session.commit()

    filtered = (await client.get("/v1/evaluations", params={"judge_type": "deterministic"})).json()
    assert [r["id"] for r in filtered] == [str(det_id)]

    everything = (await client.get("/v1/evaluations")).json()
    assert {r["id"] for r in everything} == {str(det_id), str(llm_id)}


async def test_failed_run_exposes_failure_reason(
    client: AsyncClient, db_session, mock_runner: None
) -> None:
    """Run FAILED devolve o motivo na API (antes só o status "failed").

    Dataset vazio, erro estrutural no runner e processo morto no meio produziam
    o mesmo `failed` na listagem: sem `failure_reason` o usuário não tinha como
    saber o que corrigir (adicionar samples? olhar o gateway? reenfileirar?).
    """
    ds = (await client.post("/v1/datasets", json={"name": "ds-reason"})).json()["id"]
    failed_id = uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=failed_id,
            dataset_id=uuid.UUID(ds),
            model="m",
            judge_type=JudgeType.DETERMINISTIC,
            status=RunStatus.FAILED,
            failure_reason="dataset sem samples: não havia nada a avaliar",
        )
    )
    ok_id = uuid.uuid4()
    db_session.add(
        EvaluationRun(
            id=ok_id,
            dataset_id=uuid.UUID(ds),
            model="m",
            judge_type=JudgeType.DETERMINISTIC,
            status=RunStatus.DONE,
        )
    )
    await db_session.commit()

    listed = (await client.get("/v1/evaluations")).json()
    reason_by_id = {r["id"]: r["failure_reason"] for r in listed}
    assert reason_by_id[str(failed_id)] == "dataset sem samples: não havia nada a avaliar"
    # Run que não falhou não inventa motivo.
    assert reason_by_id[str(ok_id)] is None

    detail = (await client.get(f"/v1/evaluations/{failed_id}")).json()
    assert detail["failure_reason"] == "dataset sem samples: não havia nada a avaliar"
