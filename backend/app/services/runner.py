"""Runner: orquestra a avaliação de uma EvaluationRun de ponta a ponta."""

import asyncio
import time
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.time import utcnow_naive
from app.models.dataset import Sample
from app.models.evaluation import (
    EvaluationResult,
    EvaluationRun,
    JudgeType,
    RunStatus,
)
from app.services import metrics
from app.services.http_retry import post_with_retry
from app.services.judge_deterministic import DeterministicJudge
from app.services.judge_llm import LLMJudge


class EvaluationRunner:
    """Coordena modelo avaliado + judges e persiste EvaluationResult por sample."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        """Recebe a sessão de banco e as settings da aplicação."""
        self.session = session
        self.settings = settings
        self.det_judge = DeterministicJudge()
        self.llm_judge = LLMJudge(
            gateway_url=settings.GATEWAY_URL,
            # O judge usa JUDGE_API_KEY (se definida) para não dividir o
            # rate-limit do gateway com o modelo avaliado (GATEWAY_API_KEY).
            api_key=settings.JUDGE_API_KEY or settings.GATEWAY_API_KEY,
            model=settings.JUDGE_MODEL,
        )

    async def close(self) -> None:
        """Fecha o client HTTP do LLMJudge (chamar sempre após run(), inclusive em falha)."""
        await self.llm_judge.close()

    async def run(self, run_id: uuid.UUID) -> None:
        """Executa uma run completa: pending -> running -> done (ou failed).

        1. Busca EvaluationRun, seta status=RUNNING e commita
        2. Busca todos os Samples do dataset associado
        3. Processa as samples concorrentemente (RUN_CONCURRENCY de cada vez):
           chama o modelo avaliado via gateway, roda o judge conforme
           run.judge_type e monta um EvaluationResult
        4. Persiste um EvaluationResult por vez, com commit por sample — uma
           run com 500 samples não perde tudo se o processo morrer no meio
        5. Falha ao chamar o modelo em UMA sample vira um EvaluationResult de
           erro (score=None + motivo); não derruba a run inteira
        6. Seta status=DONE + finished_at e commita
        7. Em exceção estrutural (ex: falha ao buscar samples/banco): seta
           status=FAILED, commita e re-levanta
        """
        run = await self.session.get(EvaluationRun, run_id)
        if run is None:
            raise ValueError(f"EvaluationRun {run_id} não encontrada")

        run.status = RunStatus.RUNNING
        await self.session.commit()
        # Marca o início para o histograma de duração: uma run lenta por
        # rate-limit do gateway só era visível observando a UI.
        started_at = time.monotonic()

        try:
            samples = (
                await self.session.execute(
                    select(Sample).where(Sample.dataset_id == run.dataset_id)
                )
            ).scalars().all()

            if not samples:
                # Dataset sem samples: não há nada a avaliar. Marcar FAILED
                # (com finished_at) em vez de DONE com 0 resultados — o
                # "done/progress 0.0" parece sucesso sem trabalho e confunde
                # o usuário entre "avaliou e não deu nada" e "ainda carregando".
                run.status = RunStatus.FAILED
                run.finished_at = utcnow_naive()
                run.failure_reason = "dataset sem samples: não havia nada a avaliar"
                await self.session.commit()
                metrics.record_run_finished(
                    status="failed", duration_seconds=time.monotonic() - started_at
                )
                return

            semaphore = asyncio.Semaphore(max(1, self.settings.RUN_CONCURRENCY))

            async def process(sample: Sample) -> EvaluationResult:
                async with semaphore:
                    try:
                        actual_output = await self._call_model(run.model, sample.input)
                    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                        return EvaluationResult(
                            run_id=run.id,
                            sample_id=sample.id,
                            actual_output="",
                            judge_reasoning=f"erro ao chamar o modelo avaliado: {exc}",
                        )
                    return await self._build_result(run, sample, actual_output)

            # As chamadas de rede (modelo + judge) rodam concorrentemente;
            # a persistência abaixo é sequencial (AsyncSession não é
            # thread/task-safe para escrita concorrente) e INCREMENTAL: cada
            # resultado é gravado assim que a sample termina. Antes um
            # `asyncio.gather` esperava TODAS as samples para só então commitar,
            # então uma run de 500 samples que morresse no meio (ou uma falha
            # estrutural numa sample) descartava todo o trabalho já concluído —
            # o oposto do "não perde tudo se o processo morrer no meio" prometido
            # no docstring.
            pending = {asyncio.create_task(process(sample)) for sample in samples}
            try:
                while pending:
                    done, pending = await asyncio.wait(
                        pending, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        result = task.result()
                        self.session.add(result)
                        await self.session.commit()
                        # Um resultado sem nota é falha do judge/modelo (o motivo
                        # fica em judge_reasoning): é o sinal de que o gateway
                        # está fora, não um desfecho neutro.
                        metrics.record_result(
                            outcome="scored" if result.score_overall is not None else "unscored"
                        )
            finally:
                # Numa falha estrutural ninguém vai persistir o resultado das
                # samples ainda em voo: cancela para não ficar chamando modelo.
                # O `gather` ESPERA o encerramento de cada task: `cancel()` só
                # entrega o `CancelledError` no próximo `await` da task, então
                # sem ele `run()` retornava com chamadas ao provedor ainda em
                # voo — e `_run_claimed` fechava o `httpx.AsyncClient` em
                # `runner.close()` embaixo delas, transformando o erro real num
                # "Cannot send a request, as the client has been closed" na task
                # descartada.
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

            run.status = RunStatus.DONE
            run.finished_at = utcnow_naive()
            await self.session.commit()
            metrics.record_run_finished(
                status="done", duration_seconds=time.monotonic() - started_at
            )
        except Exception as exc:
            # Se a exceção veio de um flush/commit (ex: IntegrityError), a
            # transação já foi abortada pelo driver — sem rollback aqui, o
            # commit abaixo levanta PendingRollbackError e mascara o erro
            # original, deixando a run presa em RUNNING.
            await self.session.rollback()
            run.status = RunStatus.FAILED
            run.finished_at = utcnow_naive()
            # Guarda a causa para a API/UI: sem isto, um erro estrutural (banco
            # fora, IntegrityError) só aparecia em "failed" e no log do servidor.
            run.failure_reason = f"erro estrutural durante a run: {str(exc)[:500]}"
            await self.session.commit()
            metrics.record_run_finished(
                status="failed", duration_seconds=time.monotonic() - started_at
            )
            raise

    async def _build_result(
        self,
        run: EvaluationRun,
        sample: Sample,
        actual_output: str,
    ) -> EvaluationResult:
        """Monta o EvaluationResult conforme o JudgeType da run."""
        if run.judge_type == JudgeType.DETERMINISTIC:
            det = self.det_judge.evaluate(sample.input, sample.expected_output, actual_output)
            return EvaluationResult(
                run_id=run.id,
                sample_id=sample.id,
                actual_output=actual_output,
                score_fidelity=det["score_fidelity"],
                score_coherence=det["score_coherence"],
                score_instruction=det["score_instruction"],
                score_overall=sum(det.values()) / len(det),
            )

        llm = await self.llm_judge.evaluate(
            sample.input, sample.expected_output, actual_output
        )
        llm_score = llm["score_overall"]
        llm_score_val = float(llm_score) if llm_score is not None else None
        reasoning = str(llm["judge_reasoning"])

        if run.judge_type == JudgeType.LLM:
            return EvaluationResult(
                run_id=run.id,
                sample_id=sample.id,
                actual_output=actual_output,
                score_overall=llm_score_val,
                judge_reasoning=reasoning,
            )

        # BOTH: combina scores parciais do determinístico com o overall do
        # LLM. Se o judge LLM falhou (llm_score_val None), score_overall
        # também fica None em vez de mascarar a falha com a metade do valor.
        det = self.det_judge.evaluate(sample.input, sample.expected_output, actual_output)
        det_overall = sum(det.values()) / len(det)
        combined = (det_overall + llm_score_val) / 2 if llm_score_val is not None else None
        return EvaluationResult(
            run_id=run.id,
            sample_id=sample.id,
            actual_output=actual_output,
            score_fidelity=det["score_fidelity"],
            score_coherence=det["score_coherence"],
            score_instruction=det["score_instruction"],
            score_overall=combined,
            judge_reasoning=reasoning,
        )

    async def _call_model(self, model: str, prompt: str) -> str:
        """POST /v1/chat/completions no gateway (com retry); retorna o content."""
        response = await post_with_retry(
            self.llm_judge.client,
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {self.settings.GATEWAY_API_KEY}"},
            json_body={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        content = response.json()["choices"][0]["message"]["content"]
        # `content` vem null quando o provedor devolve só tool_call/chamada de
        # função, quando o gateway corta a resposta ou quando o modelo devolve
        # algo que não é texto. O `str(None)` anterior transformava isso na
        # string "None", que era enviada ao judge como se fosse a resposta do
        # modelo — e ele pontuava "None" (nota ~0 com reasoning plausível),
        # fabricando um score em vez de registrar a falha da sample. Levantar
        # ValueError faz o runner marcar a sample com actual_output="" e o
        # motivo em judge_reasoning (mesmo caminho de "erro ao chamar o modelo").
        if not isinstance(content, str) or not content.strip():
            raise ValueError(
                "resposta do modelo sem content textual (null/vazio): nada a avaliar"
            )
        return content
