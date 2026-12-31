"""Testes do fail-closed: produção não pode subir sem API_KEY."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

_BASE_KWARGS = {
    "DATABASE_URL": "sqlite+aiosqlite://",
    "GATEWAY_URL": "http://localhost:8000",
    "GATEWAY_API_KEY": "k",
}


def test_production_without_api_key_raises() -> None:
    """APP_ENV=production + API_KEY ausente deve falhar na instanciação."""
    with pytest.raises(ValidationError, match="API_KEY"):
        Settings(APP_ENV="production", **_BASE_KWARGS)  # type: ignore[arg-type]


def test_production_with_api_key_is_fine() -> None:
    """APP_ENV=production + API_KEY definida sobe normalmente."""
    settings = Settings(APP_ENV="production", API_KEY="secret", **_BASE_KWARGS)  # type: ignore[arg-type]
    assert settings.API_KEY == "secret"


def test_development_without_api_key_is_fine() -> None:
    """Fora de produção, API_KEY continua opcional (auth desabilitada)."""
    settings = Settings(APP_ENV="development", **_BASE_KWARGS)  # type: ignore[arg-type]
    assert settings.API_KEY is None


# --- CORS_ORIGINS: JSON (formato documentado) e lista separada por vírgula ---


def test_cors_origins_aceita_lista_separada_por_virgula(monkeypatch: pytest.MonkeyPatch) -> None:
    """`https://a,https://b` no ambiente não pode derrubar o import do app.

    pydantic-settings decodifica `list[str]` do ambiente como JSON: sem a
    guarda, o `Settings()` do import levantava SettingsError e o container
    morria antes do `/health`.
    """
    monkeypatch.setenv("CORS_ORIGINS", "https://a.pages.dev, https://b.example.com")

    settings = Settings(**_BASE_KWARGS)  # type: ignore[arg-type]

    assert settings.CORS_ORIGINS == ["https://a.pages.dev", "https://b.example.com"]


def test_cors_origins_uma_origem_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uma única origem, sem vírgula, também vira lista (de 1 item)."""
    monkeypatch.setenv("CORS_ORIGINS", "https://app.example.com")

    settings = Settings(**_BASE_KWARGS)  # type: ignore[arg-type]

    assert settings.CORS_ORIGINS == ["https://app.example.com"]


def test_cors_origins_json_continua_funcionando(monkeypatch: pytest.MonkeyPatch) -> None:
    """O formato documentado até agora (JSON) mantém o comportamento."""
    monkeypatch.setenv("CORS_ORIGINS", '["https://a.example.com", "https://b.example.com"]')

    settings = Settings(**_BASE_KWARGS)  # type: ignore[arg-type]

    assert settings.CORS_ORIGINS == ["https://a.example.com", "https://b.example.com"]


def test_cors_origins_vazio_vira_lista_vazia(monkeypatch: pytest.MonkeyPatch) -> None:
    """`CORS_ORIGINS=` (vazio) = nenhuma origem liberada, sem SettingsError."""
    monkeypatch.setenv("CORS_ORIGINS", "")

    settings = Settings(**_BASE_KWARGS)  # type: ignore[arg-type]

    assert settings.CORS_ORIGINS == []


# --- Intervalos dos loops de background: zero/negativo/nan falham no boot ---
#
# `orphan_sweep_loop` e `run_worker_loop` fazem `asyncio.sleep(intervalo)` e, a
# cada volta, tocam o banco. Com 0/negativo o sleep retorna na hora e o loop
# gira na velocidade da CPU (UPDATE/SELECT em série) — DoS no próprio Postgres
# causado por configuração, sem nenhum erro visível.

@pytest.mark.parametrize("campo", ["ORPHAN_SWEEP_INTERVAL_SECONDS", "RUN_WORKER_POLL_SECONDS"])
@pytest.mark.parametrize("valor", [0, -1, -0.5])
def test_intervalo_de_loop_nao_positivo_falha(campo: str, valor: float) -> None:
    """0/negativo não pode virar loop apertado: falha na instanciação."""
    with pytest.raises(ValidationError, match=campo):
        Settings(**{**_BASE_KWARGS, campo: valor})  # type: ignore[arg-type]


@pytest.mark.parametrize("campo", ["ORPHAN_SWEEP_INTERVAL_SECONDS", "RUN_WORKER_POLL_SECONDS"])
@pytest.mark.parametrize("valor", ["inf", "nan"])
def test_intervalo_de_loop_nao_finito_falha(campo: str, valor: str) -> None:
    """`nan`/`inf` (nan passa por `<= 0`) também são recusados no boot."""
    with pytest.raises(ValidationError, match=campo):
        Settings(**{**_BASE_KWARGS, campo: valor})  # type: ignore[arg-type]


def test_intervalos_de_loop_validos_continuam_aceitos() -> None:
    """Valores válidos (os defaults e um intervalo curto) seguem funcionando."""
    default = Settings(**_BASE_KWARGS)  # type: ignore[arg-type]
    assert default.RUN_WORKER_POLL_SECONDS == 10
    assert default.ORPHAN_SWEEP_INTERVAL_SECONDS == 60

    curto = Settings(
        RUN_WORKER_POLL_SECONDS=0.5,
        ORPHAN_SWEEP_INTERVAL_SECONDS=2.5,
        **_BASE_KWARGS,  # type: ignore[arg-type]
    )
    assert curto.RUN_WORKER_POLL_SECONDS == 0.5
    assert curto.ORPHAN_SWEEP_INTERVAL_SECONDS == 2.5


# --- Limites inteiros: 0/negativo não "desliga", quebra ou abre a API ---


@pytest.mark.parametrize("campo", ["RATE_LIMIT_PER_MINUTE", "MAX_REQUEST_BODY_BYTES"])
@pytest.mark.parametrize("valor", [0, -1])
def test_limite_inteiro_nao_positivo_falha(campo: str, valor: int) -> None:
    """`RATE_LIMIT_PER_MINUTE=0` deixa a API inteira em 429; `...BODY_BYTES=0`
    rejeita com 413 todo request com corpo. Os dois falham no boot."""
    with pytest.raises(ValidationError, match=campo):
        Settings(**{**_BASE_KWARGS, campo: valor})  # type: ignore[arg-type]


def test_limite_inteiro_um_e_o_piso_aceito() -> None:
    """`1` é o menor valor efetivo (rate limit apertado, corpo mínimo): aceito."""
    settings = Settings(
        RATE_LIMIT_PER_MINUTE=1,
        MAX_REQUEST_BODY_BYTES=1,
        **_BASE_KWARGS,  # type: ignore[arg-type]
    )
    assert settings.RATE_LIMIT_PER_MINUTE == 1
    assert settings.MAX_REQUEST_BODY_BYTES == 1


# --- Runner/worker: 0/negativo desarma a proteção em silêncio ---


@pytest.mark.parametrize(
    "campo",
    ["RUN_CONCURRENCY", "ORPHANED_RUN_MAX_AGE_SECONDS", "RUN_WORKER_MIN_AGE_SECONDS"],
)
@pytest.mark.parametrize("valor", [0, -1])
def test_parametro_de_runner_nao_positivo_falha(campo: str, valor: int) -> None:
    """`ORPHANED_RUN_MAX_AGE_SECONDS=0` marca toda run RUNNING como FAILED;
    `RUN_WORKER_MIN_AGE_SECONDS=0` abre corrida com o BackgroundTasks; e
    `RUN_CONCURRENCY=0` era clampado para 1 sem avisar. Todos falham no boot."""
    with pytest.raises(ValidationError, match=campo):
        Settings(**{**_BASE_KWARGS, campo: valor})  # type: ignore[arg-type]


def test_parametro_de_runner_um_e_o_piso_aceito() -> None:
    settings = Settings(
        RUN_CONCURRENCY=1,
        ORPHANED_RUN_MAX_AGE_SECONDS=1,
        RUN_WORKER_MIN_AGE_SECONDS=1,
        **_BASE_KWARGS,  # type: ignore[arg-type]
    )
    assert settings.RUN_CONCURRENCY == 1
    assert settings.ORPHANED_RUN_MAX_AGE_SECONDS == 1
    assert settings.RUN_WORKER_MIN_AGE_SECONDS == 1


# --- REDIS_URL: vazio = limiter em memória; esquema inválido falha no boot ---


def test_redis_url_vazio_vira_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """`REDIS_URL=` (ou só espaços) = limiter compartilhado desligado, sem erro."""
    monkeypatch.setenv("REDIS_URL", "   ")

    settings = Settings(**_BASE_KWARGS)  # type: ignore[arg-type]

    assert settings.REDIS_URL is None


@pytest.mark.parametrize(
    "url",
    [
        "redis://localhost:6379/0",
        "rediss://user:pw@redis.example.com:6380/1",
        "unix:///tmp/redis.sock",
        "  redis://localhost:6379/0  ",
    ],
)
def test_redis_url_com_esquema_valido_e_aceita(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """URLs que o redis-py aceita continuam passando (com `strip` nas pontas)."""
    monkeypatch.setenv("REDIS_URL", url)

    settings = Settings(**_BASE_KWARGS)  # type: ignore[arg-type]

    assert settings.REDIS_URL == url.strip()


@pytest.mark.parametrize("url", ["localhost:6379", "redis:6379", "http://redis:6379/0"])
def test_redis_url_sem_esquema_valido_falha_no_boot(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`REDIS_URL` sem `redis://` derrubava TODA rota /v1 com 500.

    `_get_redis` (core/security.py) chama `redis_async.from_url` no PRIMEIRO
    request; a URL sem esquema levanta `ValueError`, que não é `RedisError` e
    escapava de uma dependência aplicada a todos os routers `/v1`. Falhar no
    boot aponta a variável em vez de servir 500 para tudo.
    """
    monkeypatch.setenv("REDIS_URL", url)

    with pytest.raises(ValidationError, match="REDIS_URL"):
        Settings(**_BASE_KWARGS)  # type: ignore[arg-type]
