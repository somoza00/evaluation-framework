# evaluation-framework

Framework para avaliar modelos LLM: upload de datasets, execução de avaliações
(judge determinístico e/ou LLM via myown-llm-gateway) e comparação de resultados.

> **Status:** funcional (datasets, runs, judges e comparação implementados e
> testados) — ainda não é production-ready, ver checklist abaixo.

## Stack

- **Backend**: Python 3.11+ (`requires-python`), FastAPI, SQLAlchemy 2.0 (async), Alembic, PostgreSQL 16 — a imagem roda 3.14 e o CI cobre 3.11–3.14
- **Frontend**: React 19, TypeScript, Vite, Recharts (fetch nativo, sem axios)
- **Judge LLM**: myown-llm-gateway (OpenAI-compatible) na porta 8000

## Estrutura

```
evaluation-framework/
├── backend/            # FastAPI + SQLAlchemy async + Alembic
│   ├── app/
│   │   ├── api/v1/     # routers: datasets, evaluations, results
│   │   ├── core/       # config (pydantic-settings), database, logging, security, body_limit, time
│   │   ├── models/     # Dataset, Sample, EvaluationRun, EvaluationResult, enums
│   │   ├── services/   # judge_deterministic, judge_llm, http_retry, runner, worker, metrics
│   │   └── main.py     # entrypoint FastAPI (routers /v1, /health, /metrics, sweeps)
│   ├── entrypoint.sh   # alembic upgrade head (com retry) + uvicorn na 8001
│   ├── migrations/     # Alembic (env.py async)
│   └── tests/
├── frontend/           # React 19 + Vite + TS
│   └── src/
│       ├── components/ # DatasetUpload, RunEvaluation, ResultsTable, ModelComparison
│       └── pages/      # Datasets, Evaluations, Results
├── docker-compose.yml  # db (5434), backend (8001), frontend (5174)
└── .github/workflows/  # ci.yml: ruff + mypy + pytest / tsc + vite build / audit / migrations / docker-build
                        # cd.yml: deploy (Cloud Run + Cloudflare Pages) após CI verde na main — ver "Deploy (CD)"
```

## Como rodar

```bash
docker compose up --build
```

- Frontend: http://localhost:5174
- Backend API: http://localhost:8001 (docs em /docs)
- Postgres: `localhost:5434` no host (`db:5432` na rede interna). A 5434 (e não
  5433) evita o choque com o Postgres do `myown-llm-gateway`, que roda junto —
  o gateway é o judge LLM. Ajuste com `EVAL_DB_PORT` no `.env`. O publish é só
  em **`127.0.0.1`**: as credenciais de dev são fixas (`eval`/`eval`) e não há
  TLS, então nada de expor o banco para a rede local; `psql`/`alembic` em
  `localhost` continuam funcionando.

Para o backend rodando local (fora do compose), crie `backend/.env` a partir do
`.env.example` da raiz — **nunca commitar `.env`**.

## Variáveis de ambiente (backend)

| Variável | Descrição | Default (dev) |
|---|---|---|
| `DATABASE_URL` | connection string asyncpg | `postgresql+asyncpg://eval:eval@localhost:5434/evaluation` (porta 5434 é a publicada pelo compose no host) |
| `GATEWAY_URL` | URL do myown-llm-gateway | `http://localhost:8000` |
| `GATEWAY_API_KEY` | chave virtual do gateway | `sk-local` |
| `JUDGE_MODEL` | modelo usado como judge | `deepseek/deepseek-chat` |
| `JUDGE_API_KEY` | chave virtual do gateway usada pelo judge; vazio = usa a mesma de `GATEWAY_API_KEY` | _(vazio, dev)_ |
| `APP_ENV` | ambiente (`development`/`production`); em `production` exige `API_KEY` (fail-closed) | `development` |
| `CORS_ORIGINS` | origens permitidas no CORS (JSON ou lista separada por vírgula; vazio = nenhuma) | `["http://localhost:5174"]` |
| `API_KEY` | chave da própria API (header `X-API-Key`); vazio = auth desabilitada | _(vazio, dev)_ |
| `RATE_LIMIT_PER_MINUTE` | requests/min por IP antes de 429 | `120` |
| `RUN_CONCURRENCY` | samples processadas em paralelo por run | `5` |
| `TRUST_PROXY_HEADERS` | usa `X-Forwarded-For` (em vez do IP da conexão TCP) no rate limit — só ative atrás de um proxy confiável | `false` |
| `MAX_REQUEST_BODY_BYTES` | corpo de request além disso leva 413 antes de ser lido | `25000000` |
| `ORPHANED_RUN_MAX_AGE_SECONDS` | idade mínima pra run presa em `RUNNING` ser marcada `FAILED` pelo sweep de órfãs | `300` |
| `ORPHAN_SWEEP_INTERVAL_SECONDS` | intervalo entre passadas do sweep de órfãs (roda no boot e depois periodicamente; sem a repetição, run interrompida pouco antes do restart ficava `RUNNING` para sempre) | `60` |
| `REDIS_URL` | Redis pro rate limit **compartilhado** entre workers/réplicas; vazio = limiter em memória (cobre só 1 processo) | _(vazio)_ |
| `RUN_WORKER_ENABLED` | liga o worker durável que reivindica runs `PENDING` presas (rede de segurança do dispatch); desligue em ambientes onde não se quer o loop | `true` |
| `RUN_WORKER_MIN_AGE_SECONDS` | idade mínima de uma run `PENDING` para o worker reivindicá-la (evita corrida com o `BackgroundTasks` do request) | `30` |
| `RUN_WORKER_POLL_SECONDS` | intervalo entre varreduras do worker | `10` |

Se `API_KEY` estiver definida, defina também `VITE_API_KEY` (mesmo valor) para
o frontend anexar o header `X-API-Key` nas chamadas — ver `.env.example` na
raiz e `frontend/src/api.ts`.

Com `APP_ENV=production`, o processo **recusa subir sem `API_KEY`** (fail-closed
— ver `Settings` em `app/core/config.py`); `/docs`, `/redoc` e `/openapi.json`
também ficam desabilitados nesse modo.

### Threat model do `X-API-Key` (leia antes de confiar demais nisso)

`API_KEY`/`VITE_API_KEY` é um token de capacidade compartilhado, embutido no
bundle JS do frontend — qualquer um que abra o DevTools no navegador de quem
acessa o frontend consegue ler a chave. Isso é aceitável para uma ferramenta
interna atrás de rede confiável (VPN, rede interna), mas **não** é autenticação
de usuário: não há como revogar o acesso de uma pessoa específica, nem
distinguir quem fez uma run. Para expor isto publicamente ou multi-tenant,
é necessário login de verdade (sessão/cookie) antes de continuar usando
`X-API-Key` só para service-to-service.

## Endpoints (v1)

Lista completa das rotas registradas em `backend/app/api/v1/*.py` (datasets,
evaluations, results). `limit`/`offset` são `limit`-paginados; `{id}` é UUID
malformado → 422.

```
POST   /v1/datasets                                # 201; {name, description}
GET    /v1/datasets?q=&limit=&offset=              # lista com samples_count; `q` busca por nome
GET    /v1/datasets/{id}                           # detalhe com samples_count (404 se não existir)
PATCH  /v1/datasets/{id}                           # edita name/description (parcial)
DELETE /v1/datasets/{id}                           # 204; 409 se o dataset já tem runs
POST   /v1/datasets/{id}/samples                   # 201, em lote; 422 se a lista vier vazia
GET    /v1/datasets/{id}/samples?limit=&offset=    # samples paginados (total/limit/offset/count)
DELETE /v1/datasets/{id}/samples/{sample_id}       # 204; 409 se a sample já foi avaliada
POST   /v1/evaluations                             # 202: cria a run e dispara o runner
GET    /v1/evaluations?status=&model=&dataset_id=&judge_type=&limit=&offset=
GET    /v1/evaluations/{id}                        # detalhe com progresso e failure_reason
POST   /v1/evaluations/{id}/retry                  # 202; 409 se a run está RUNNING ou DONE
DELETE /v1/evaluations/{id}                        # 204: remove a run e os resultados dela; 409 se a run está RUNNING
GET    /v1/results/{run_id}?limit=&offset=         # resultados paginados + médias + total
GET    /v1/results/{run_id}/export                 # CSV (todas as samples da run, para planilha)
GET    /v1/results/compare?runs=id1,id2            # até 10 runs por comparação
```

Fora de `/v1` (sem `X-API-Key`, como o `/health`): `GET /metrics` expõe, no
formato de scrape do Prometheus, os contadores que o runner incrementa —
`eval_runs_finished_total{status}`, `eval_results_persisted_total{outcome}`
(`scored`/`unscored`: resultado sem nota = falha do judge/modelo) e o histograma
`eval_run_duration_seconds`. Só agregados: nenhum dado de dataset ou de usuário.

## Schema (resumo)

- `datasets`: id, name, description, created_at
- `samples`: id, dataset_id, input, expected_output, metadata (jsonb)
- `evaluation_runs`: id, dataset_id, model, judge_type (enum), status (enum), created_at, finished_at
- `evaluation_results`: id, run_id, sample_id, actual_output, scores, judge_reasoning, metadata (jsonb)

## Desenvolvimento (Makefile)
O repo tem um `Makefile` que espelha o CI: `make config` (valida o compose), `make venv` (cria o `.venv` do backend), `make lint` (ruff+mypy), `make test` (ruff+mypy+pytest com piso de cobertura de 90% no backend, já injeta o env mínimo que o `Settings` exige), `make audit` (pip-audit, igual ao job `dependency-audit`), `make frontend-build` (npm ci + build), `make docker-build` (as duas imagens com as tags do CI) e `make migrate-smoke` (aplica e desfaz as migrations num Postgres descartável, como o job `migrations` do CI). `make ci` encadeia os jobs que rodam sem serviço externo (config, test, frontend-build, audit, docker-build); `make scan` (Trivy) e `make migrate-smoke` (precisa do `docker compose up -d db`) ficam de fora e rodam à parte.

## Manutenção recente
Melhorias de robustez/ops aplicadas: container **non-root** (backend e
frontend), **healthchecks** de backend (`/health` checando banco) e frontend
(via node), `restart: unless-stopped` nos serviços, **Dependabot** (pip/npm/
docker/docker-compose/actions), **`Makefile`** (config/venv/lint/test/frontend-build) e
normalização LF (`.gitattributes`). Referência às mudanças de configuração —
não alteram o comportamento em tempo de execução.

## Deploy (CD)

`.github/workflows/cd.yml` dispara **depois que a workflow `CI` termina com
sucesso na `main`** (`workflow_run`, `branches: [main]`), com `concurrency:
cd-main` e `cancel-in-progress: false` (um deploy por vez; um deploy em
andamento não é cancelado). O checkout usa o `head_sha` do run da CI.

Há três jobs:

1. `preflight` — confere se as credenciais/configurações abaixo existem. Se
   faltar alguma, o deploy é **pulado com aviso** (annotation + summary), em vez
   de deixar o CD vermelho em todo merge.
2. `deploy-backend` — `google-github-actions/auth` (Workload Identity
   Federation, sem chave JSON) + `deploy-cloudrun` do service
   `eval-framework-backend`, a partir do `backend/Dockerfile` (`source: ./backend`),
   com `--port=8001 --allow-unauthenticated --no-cpu-throttling
   --max-instances=4`, `APP_ENV=production`, `GATEWAY_URL`, `JUDGE_MODEL`,
   `CORS_ORIGINS` (de `CORS_ORIGINS_PROD`) e os segredos do Secret Manager
   abaixo. Depois faz um **smoke test** em `GET <url>/health` (repete por ~150 s
   para cobrir o cold start do banco): se não responder 200, o deploy falha
   antes de o frontend subir.
3. `deploy-frontend` — só roda se `deploy-backend` teve sucesso; `npm ci` +
   `npm run build` com `VITE_API_BASE_URL` = URL do Cloud Run e `VITE_API_KEY` =
   `PROD_API_KEY` (a chave fica no bundle — ver "Threat model" acima) e publica em
   **Cloudflare Pages** (`wrangler pages deploy dist`).

Configuração necessária (Settings → Secrets and variables → Actions):

| Nome | Tipo | Usado em |
|---|---|---|
| `GCP_WORKLOAD_IDP_PROVIDER` | secret | `auth` (WIF) |
| `GCP_SERVICE_ACCOUNT_EMAIL` | secret | `auth` (service account) |
| `PROD_API_KEY` | secret | `VITE_API_KEY` do build do frontend |
| `CLOUDFLARE_API_TOKEN` | secret | `wrangler pages deploy` |
| `GCP_REGION` | variable | `deploy-cloudrun` |
| `GATEWAY_URL` | variable | env do backend (`GATEWAY_URL`) |
| `JUDGE_MODEL` | variable | env do backend (`JUDGE_MODEL`) |
| `CORS_ORIGINS_PROD` | variable | env do backend (`CORS_ORIGINS`) |
| `CLOUDFLARE_ACCOUNT_ID` | variable | `wrangler pages deploy` |
| `CLOUDFLARE_PROJECT_NAME` | variable | `wrangler pages deploy` (`--project-name`) |

No GCP Secret Manager (versão `latest`, lidos pelo `deploy-cloudrun`):
`database-url` → `DATABASE_URL`; `gateway-api-key` → `GATEWAY_API_KEY`;
`api-key` → `API_KEY`.

## Checklist de produção

🔴 **Blocking**
- [x] `alembic upgrade head` no entrypoint do container (`backend/entrypoint.sh`,
      antes do `exec uvicorn`) — em produção o `create_all` de dev fica
      desligado (`APP_ENV=production`, ver `main.py`)
- [x] Migration de índices/unique constraint criada (`migrations/versions/20260815_*`)
- [x] `API_KEY` obrigatória em produção — o processo recusa subir sem ela
      (`APP_ENV=production` + `Settings`, fail-closed)
- [x] `GATEWAY_API_KEY` sem fallback silencioso no compose (`${VAR:?...}`)
- [x] Testes reais de API, judges (incl. falha do LLM judge) e runner E2E

🟡 **Importante**
- [x] CORS restrito à origem do frontend (métodos/headers também restritos)
- [x] Auth por API key (`X-API-Key`, comparação em tempo constante) + rate
      limit por IP (com suporte opcional a `X-Forwarded-For` atrás de proxy)
- [x] Judge LLM: falha vira `score=None` + motivo, nunca `0.0`
- [x] Retry com backoff (429/5xx) nas chamadas ao gateway
- [x] Processamento de samples concorrente (`RUN_CONCURRENCY`) + isolamento
      de falha por sample (uma sample com erro não derruba a run inteira)
- [x] Commit por sample (não mais um único commit no fim da run)
- [x] Recovery de runs presas em `RUNNING` (sweep no boot + periódico a cada
      `ORPHAN_SWEEP_INTERVAL_SECONDS`; roda mesmo com `RUN_WORKER_ENABLED=false`)
- [x] `/health` verifica o banco (sem vazar detalhe de exceção em produção);
      healthcheck do backend no compose
- [x] Paginação em `GET /datasets` e `GET /evaluations`
- [x] Índices nas FKs + `UNIQUE(run_id, sample_id)`
- [x] Logs estruturados (JSON) + request-id por request; eventos de auth
      (401/429) num logger dedicado (`app.security`)
- [x] Validação de tamanho de payload (por campo, por request via
      `MaxBodySizeMiddleware`, e por nº de samples)
- [x] `/docs`, `/redoc`, `/openapi.json` desabilitados em produção
- [x] Imagens Docker pinadas por digest + container roda non-root + CI
      builda e escaneia (Trivy) as imagens
- [x] `pip-audit` no CI + Dependabot (pip/npm/docker/docker-compose/actions)
- [x] Rede de segurança para run `PENDING` (worker durável,
      `app/services/worker.py` + `run_worker_loop` no startup): a run que ficou
      pendente por dispatch perdido/restart é reivindicada e executada
- [ ] Fila de verdade (arq/Celery) com broker: o worker roda no próprio processo
      (`asyncio`), então run interrompida em `RUNNING` ainda vira `FAILED` em
      vez de ser retomada (os resultados já commitados por sample se mantêm)
- [x] Rate limit compartilhado via Redis (`REDIS_URL`, opt-in): contadores
      somados entre workers/réplicas; sem Redis (ou se ele cair) cai no
      limiter em memória por processo

🟢 **Nice-to-have**
- [x] Métricas Prometheus em `GET /metrics` (sem auth, só agregados: runs
      terminadas por status, resultados persistidos, duração)
- [ ] Tracing (OTel) e alertas em cima dessas métricas (ex.: Grafana/Alertmanager)
- [ ] Build estático do frontend (nginx) em vez do vite dev server no container
- [ ] `ON DELETE CASCADE` + estratégia de backup do Postgres
- [ ] Testes de frontend + eslint
- [x] CD (`.github/workflows/cd.yml`): deploy disparado pelo CI verde na main
      (`workflow_run`), serializado por `concurrency` (um deploy por vez)
- [ ] Lockfile de dependências Python (pip-tools/uv) — hoje `pyproject.toml`
      usa ranges (`>=`); build não é 100% reprodutível
- [ ] Autenticação de usuário de verdade (sessão/cookie) em vez de uma
      API key compartilhada — ver "Threat model" acima
