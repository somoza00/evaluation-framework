"""Configuração central da aplicação via pydantic-settings."""

import json
import math
from typing import Annotated, Any

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Configurações lidas de variáveis de ambiente ou de backend/.env.

    DATABASE_URL, GATEWAY_URL e GATEWAY_API_KEY são obrigatórias;
    sem elas (ou sem o arquivo .env) a instanciação falha de propósito.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    DATABASE_URL: str
    GATEWAY_URL: str
    GATEWAY_API_KEY: str
    # Chave virtual do gateway usada pelo judge (pontuação). Separada de
    # GATEWAY_API_KEY (modelo avaliado) para o rate-limit do gateway não ser
    # dividido entre modelo e judge numa mesma run. Vazio = usa a mesma de
    # GATEWAY_API_KEY (compatibilidade com deploy existente).
    JUDGE_API_KEY: str | None = None
    JUDGE_MODEL: str = "deepseek/deepseek-chat"
    APP_ENV: str = "development"
    # `NoDecode`: sem isso o pydantic-settings tenta `json.loads` no valor vindo
    # do ambiente ANTES de qualquer validador — `https://a,https://b` morria com
    # SettingsError no import (ver `_cors_origins_aceita_lista_separada_por_virgula`).
    CORS_ORIGINS: Annotated[list[str], NoDecode] = ["http://localhost:5174"]

    # Chave de autenticação da própria API (header X-API-Key). None = auth
    # desabilitada (dev). Em produção, defina para fechar a API.
    API_KEY: str | None = None
    # Requests/minuto por IP antes de responder 429 (rate limit simples, em
    # memória — suficiente para um único processo; não substitui um limiter
    # compartilhado se a API rodar com múltiplos workers/réplicas).
    RATE_LIMIT_PER_MINUTE: int = 120
    # Redis (opcional) para o rate limit COMPARTILHADO entre workers/réplicas.
    # Vazio = limiter em memória por processo (só cobre 1 processo). Se definido,
    # os contadores são somados no Redis; se o Redis cair, cai no local.
    REDIS_URL: str | None = None
    # Samples processadas em paralelo por run (chamadas ao gateway são
    # I/O-bound; processamento serial era o gargalo de performance).
    RUN_CONCURRENCY: int = 5
    # No startup, runs presas em RUNNING só são marcadas como FAILED se
    # mais antigas que isto (segundos). Evita que um deploy rolling marque
    # como falha uma run ainda ativa na instância anterior.
    ORPHANED_RUN_MAX_AGE_SECONDS: int = 300
    # O sweep de órfãs também roda periodicamente (não só no boot): uma run
    # interrompida HÁ MENOS de ORPHANED_RUN_MAX_AGE_SECONDS na hora do restart
    # era poupada na única passada e ficava RUNNING para sempre (o worker só
    # reivindica PENDING). Este é o intervalo entre passadas.
    ORPHAN_SWEEP_INTERVAL_SECONDS: float = 60.0
    # Worker durável: reivindica e executa runs PENDING presas (ex.: dispatch
    # perdido num restart). Desligue em ambientes onde não se quer o loop.
    RUN_WORKER_ENABLED: bool = True
    # Só reivindica runs PENDING mais antigas que isto (evita corrida com o
    # BackgroundTasks, que começa a run imediatamente no request).
    RUN_WORKER_MIN_AGE_SECONDS: int = 30
    # Intervalo entre varreduras do worker (segundos).
    RUN_WORKER_POLL_SECONDS: float = 10.0
    # Confia no header X-Forwarded-For para extrair o IP real do cliente no
    # rate limit. Só ative se a API estiver de fato atrás de um proxy que
    # SEMPRE sobrescreve esse header (Traefik/nginx) — sem isso, um cliente
    # direto pode forjar o header e furar o rate limit por IP.
    TRUST_PROXY_HEADERS: bool = False
    # Corpo de request além disso é rejeitado (413) antes de ser lido por
    # completo — Pydantic só valida depois do body inteiro bufferizado, o
    # que por si só não impede o consumo de memória. Default folgado o
    # bastante para o maior POST /samples legítimo (500 samples x ~40KB).
    MAX_REQUEST_BODY_BYTES: int = 25_000_000

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _cors_origins_aceita_lista_separada_por_virgula(cls, value: Any) -> Any:
        """Aceita `https://a,https://b` (e uma origem só), não só JSON.

        `CORS_ORIGINS` é `list[str]`, e o pydantic-settings só decodifica lista
        vinda do ambiente como JSON (`json.loads`). Na prática, `CORS_ORIGINS`
        com duas origens — o que acontece no deploy (Cloud Run + Cloudflare
        Pages) e é o formato natural de uma Variable do repositório usada pelo
        CD — derrubava o processo no IMPORT com
        `SettingsError: error parsing value for field "CORS_ORIGINS"`: o
        container morria antes de abrir o `/health`, com stack de pydantic no
        log e nenhuma pista do formato certo.

        JSON continua funcionando igual (qualquer valor começando com `[` vai
        para `json.loads`); string vazia vira lista vazia (nenhuma origem).
        """
        if not isinstance(value, str):
            return value
        raw = value.strip()
        if raw.startswith("["):
            return json.loads(raw)
        return [origin.strip() for origin in raw.split(",") if origin.strip()]

    @field_validator("API_KEY", mode="before")
    @classmethod
    def _blank_api_key_means_disabled(cls, value: str | None) -> str | None:
        """`API_KEY=` vazio no .env deve significar "auth desabilitada", não
        uma chave literal de string vazia (que bloquearia toda a API)."""
        return value or None

    @field_validator("REDIS_URL", mode="before")
    @classmethod
    def _blank_redis_url_means_disabled(cls, value: Any) -> Any:
        """`REDIS_URL=` (vazio, como no `.env.example`) = sem limiter compartilhado.

        Sem isto, o `.env` copiado do exemplo deixava a string vazia, que já é
        falsy para o `_get_redis`, mas um valor só de espaços ligava o cliente
        com uma URL sem sentido. `strip` e vazio -> `None` mantêm o contrato
        "vazio = desligado".
        """
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("REDIS_URL")
    @classmethod
    def _redis_url_tem_esquema_valido(cls, value: str | None) -> str | None:
        """`REDIS_URL` precisa de um esquema que o redis-py aceite.

        O cliente do rate limit compartilhado nasce no PRIMEIRO request
        (`core/security.py::_get_redis`), onde só `RedisError` é capturado —
        `redis_async.from_url("localhost:6379")` levanta `ValueError` ("Redis URL
        must specify one of the following schemes: redis://, rediss://, unix://")
        e a exceção subia crua de uma dependência aplicada a TODOS os routers
        `/v1`: um `REDIS_URL` digitado sem o `redis://` virava **500 em toda
        requisição** da API, sem nenhum erro no boot. O myown-llm-gateway irmão
        monta o pool no import e falha na subida com a mesma URL; aqui o
        equivalente é falhar no boot, apontando a variável.

        O scheme é comparado em minúsculas e sem espaço nas pontas (o `strip` do
        validador anterior): `redis://host:6379/0`, `rediss://...` e `unix://...`
        seguem válidos, com ou sem senha embutida.
        """
        if value is None:
            return None
        scheme = value.split("://", 1)[0].lower() if "://" in value else ""
        if scheme not in {"redis", "rediss", "unix"}:
            raise ValueError(
                "REDIS_URL precisa de um esquema aceito pelo redis-py "
                "(redis://, rediss:// ou unix://) — ex.: redis://redis:6379/0"
            )
        return value

    @field_validator("ORPHAN_SWEEP_INTERVAL_SECONDS", "RUN_WORKER_POLL_SECONDS")
    @classmethod
    def _positive_loop_interval(cls, value: float) -> float:
        """Intervalo dos loops de background precisa ser finito e > 0.

        `orphan_sweep_loop` e `run_worker_loop` fazem `await asyncio.sleep(intervalo)`
        a cada volta e, em cada volta, tocam o banco (o sweep roda um UPDATE nas
        runs órfãs; o worker faz SELECT das PENDING). Com 0 ou negativo o
        `asyncio.sleep` retorna na hora e o loop passa a girar o mais rápido que
        a CPU deixar: um `.env` com `RUN_WORKER_POLL_SECONDS=0` — ou
        `ORPHAN_SWEEP_INTERVAL_SECONDS=` convertido de forma inesperada — virava
        milhares de queries por segundo contra o Postgres, ou seja, um DoS no
        próprio banco causado por configuração, sem nenhum erro aparecendo.

        `nan` também passa por `value <= 0` (comparação com nan é sempre False),
        então o teste é `isfinite`. Falhar no boot (SettingsError com o nome da
        variável) é melhor que aceitar o valor e martelar o banco em silêncio —
        o mesmo tratamento que os stacks irmãos dão aos timeouts de Redis/agente.
        """
        if not math.isfinite(value) or value <= 0:
            raise ValueError(
                "os intervalos dos loops de background (ORPHAN_SWEEP_INTERVAL_SECONDS, "
                "RUN_WORKER_POLL_SECONDS) precisam ser finitos e maiores que zero"
            )
        return value

    @field_validator("RATE_LIMIT_PER_MINUTE", "MAX_REQUEST_BODY_BYTES")
    @classmethod
    def _positive_int_limit(cls, value: int) -> int:
        """Limites inteiros de proteção precisam ser >= 1.

        `RATE_LIMIT_PER_MINUTE=0` não desliga o rate limit: nos dois limiters
        a comparação vira `>= 0` / `> 0`, então TODO request leva 429 (a API
        inteira parece fora do ar) e o operador não vê erro nenhum no boot.
        `MAX_REQUEST_BODY_BYTES=0` rejeita com 413 qualquer request com corpo.
        Falhar no boot, apontando a variável, é o mesmo contrato que o
        myown-llm-gateway e o study-memory-agent já aplicam a estes dois campos.
        """
        if value < 1:
            raise ValueError(
                "RATE_LIMIT_PER_MINUTE e MAX_REQUEST_BODY_BYTES precisam ser maiores ou iguais a 1"
            )
        return value

    @field_validator("RUN_CONCURRENCY", "ORPHANED_RUN_MAX_AGE_SECONDS", "RUN_WORKER_MIN_AGE_SECONDS")
    @classmethod
    def _positive_worker_int(cls, value: int) -> int:
        """Parâmetros inteiros do runner/worker precisam ser >= 1.

        `ORPHANED_RUN_MAX_AGE_SECONDS=0` (ou negativo) faz o sweep de órfãs
        marcar como FAILED toda run RUNNING — inclusive uma que acabou de
        começar, inclusive a run ativa de outra instância num deploy rolling;
        `RUN_WORKER_MIN_AGE_SECONDS=0` remove a janela que evita a corrida
        entre o worker e o `BackgroundTasks` do request (dois runners para a
        mesma run, que estoura a unique `(run_id, sample_id)`); e
        `RUN_CONCURRENCY=0` era clampado em silêncio para 1 no runner, longe
        do valor que o operador configurou. Falhar no boot, apontando a
        variável, é o mesmo contrato dos intervalos e limites acima.
        """
        if value < 1:
            raise ValueError(
                "RUN_CONCURRENCY, ORPHANED_RUN_MAX_AGE_SECONDS e "
                "RUN_WORKER_MIN_AGE_SECONDS precisam ser maiores ou iguais a 1"
            )
        return value

    @model_validator(mode="after")
    def _api_key_required_in_production(self) -> "Settings":
        """Fail-closed: em produção, subir sem API_KEY é um deploy aberto por
        acidente — melhor o processo nem iniciar do que servir sem auth."""
        if self.APP_ENV == "production" and self.API_KEY is None:
            raise ValueError(
                "APP_ENV=production exige API_KEY definida "
                "(auth da API não pode ficar desabilitada em produção)"
            )
        return self


settings = Settings()  # type: ignore[call-arg]  # campos obrigatórios vêm do ambiente/.env, não de kwargs
