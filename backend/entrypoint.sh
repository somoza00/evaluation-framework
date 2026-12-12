#!/bin/sh
# Roda as migrations Alembic antes de subir a API — sem isso, produção
# dependia do create_all no startup do FastAPI (dev-only, sem histórico de
# schema). Idempotente: "upgrade head" é no-op se o banco já está atualizado.
set -e

# O banco pode não estar pronto no instante em que o container sobe. No compose
# local isso é coberto pelo `depends_on: db: service_healthy`; no Cloud Run (ver
# .github/workflows/cd.yml) NÃO existe essa espera — o Neon acorda sob demanda e
# um deploy recém-mergeado costuma ser a primeira conexão depois de o banco
# dormir. Com `alembic upgrade head` rodando uma única vez, um "connection
# refused"/"timeout expired" transitório derrubava o container; o Cloud Run
# reiniciava, tentava de novo e o serviço ficava em crash-loop (cada reinício
# com backoff maior) por causa de um banco que só precisava de alguns segundos.
# As tentativas são FIXAS de propósito: migration quebrada de verdade (erro de
# SQL, revisão duplicada) tem de falhar rápido e alto, não ficar em retry.
DB_WAIT_ATTEMPTS="${DB_WAIT_ATTEMPTS:-10}"
DB_WAIT_DELAY_SECONDS="${DB_WAIT_DELAY_SECONDS:-3}"

attempt=1
# `until` em vez de `if`: com `set -e`, um comando que falha dentro de `if`
# não aborta o script, e a falha vira a própria condição do laço.
until alembic upgrade head; do
    if [ "$attempt" -ge "$DB_WAIT_ATTEMPTS" ]; then
        echo "[entrypoint] migrations falharam apos ${attempt} tentativas; saindo para o orquestrador reiniciar" >&2
        exit 1
    fi
    echo "[entrypoint] migrations falharam (tentativa ${attempt}/${DB_WAIT_ATTEMPTS}); retentando em ${DB_WAIT_DELAY_SECONDS}s" >&2
    attempt=$((attempt + 1))
    sleep "$DB_WAIT_DELAY_SECONDS"
done

# --limit-concurrency: teto grosseiro de conexões simultâneas (não existe
# flag de tamanho de body no uvicorn — isso é feito em app/core/body_limit.py).
exec uvicorn app.main:app --host 0.0.0.0 --port 8001 --limit-concurrency 100
