"""Autenticação por API key e rate limit em memória para a API pública.

A API hoje é 100% aberta: qualquer um que alcance o backend cria datasets,
dispara runs e gasta tokens reais do gateway. As duas dependências abaixo
fecham isso sem exigir infraestrutura nova (sem Redis, sem serviço extra).
"""

import hmac
import logging
import time
from collections import defaultdict

import redis.asyncio as redis_async
from fastapi import Header, HTTPException, Request
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.logging import request_id_var

security_logger = logging.getLogger("app.security")

# Cliente Redis opcional para o rate limit compartilhado (lazy).
_redis_client: redis_async.Redis | None = None
_redis_initialized = False


# Teto de tempo de CADA comando ao Redis (leitura/resposta) e do handshake TCP.
# O `from_url` acima é criado sem deadline nenhum: um Redis que aceita a conexão
# e nunca responde (conexão meio-aberta depois de troca de rede/VPN, host
# suspenso, NAT expirando a sessão ociosa) deixava o comando pendurado PARA
# SEMPRE. O fallback documentado — "se o Redis cair, cai no limiter em memória"
# — depende de a chamada LEVANTAR `RedisError`: sem timeout ela não levanta,
# só não retorna, e TODA rota /v1 (auth/rate limit são dependências de todos os
# routers) ficava presa esperando o Redis, sem 429 e sem resposta. Com o teto, o
# caso vira `RedisError` em ~1s e o limiter local assume. É o mesmo remédio que
# o cliente Redis do myown-llm-gateway já usa (REDIS_SOCKET_TIMEOUT_SECONDS).
_REDIS_SOCKET_TIMEOUT_SECONDS = 1.0
_REDIS_CONNECT_TIMEOUT_SECONDS = 1.0


def _get_redis() -> redis_async.Redis | None:
    """Cliente Redis do rate limit compartilhado, ou None se REDIS_URL não estiver setada."""
    global _redis_client, _redis_initialized
    if not settings.REDIS_URL:
        return None
    if not _redis_initialized:
        _redis_client = redis_async.from_url(
            settings.REDIS_URL,
            socket_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=_REDIS_CONNECT_TIMEOUT_SECONDS,
        )
        _redis_initialized = True
    return _redis_client


async def close_redis() -> None:
    """Fecha o cliente Redis compartilhado e zera o cache do módulo (shutdown).

    O cliente é lazy e vive num global do módulo. Sem fechá-lo no shutdown o
    pool de conexões do redis-py só era liberado quando o processo morresse —
    em qualquer ciclo de vida por app (testes com lifespan, reload do uvicorn)
    sobrava um pool órfão. Zerar `_redis_initialized` também garante que um
    próximo ciclo crie um cliente novo em vez de reutilizar um já fechado.
    Idempotente: sem cliente criado é no-op.
    """
    global _redis_client, _redis_initialized
    client, _redis_client = _redis_client, None
    _redis_initialized = False
    if client is not None:
        await client.aclose()


def _client_ip(request: Request) -> str:
    """IP do cliente para fins de rate limit.

    Por padrão usa a conexão TCP direta (request.client.host). Se
    TRUST_PROXY_HEADERS estiver ativa, usa o primeiro IP de
    X-Forwarded-For — só é seguro se a API estiver de fato atrás de um
    proxy confiável que sempre sobrescreve esse header (senão um cliente
    direto forja o header e cada request "vira" um IP diferente).
    """
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def require_api_key(
    request: Request, x_api_key: str | None = Header(default=None)
) -> None:
    """Valida o header X-API-Key contra settings.API_KEY (comparação em
    tempo constante — hmac.compare_digest evita timing attack).

    Se API_KEY não estiver configurada (default, dev), a checagem é pulada.
    Em produção (APP_ENV=production) isso não é possível: Settings recusa
    subir sem API_KEY (ver config.py, fail-closed).
    """
    if settings.API_KEY is None:
        return
    # Comparação em BYTES: `hmac.compare_digest` levanta TypeError quando algum
    # dos lados é `str` não-ASCII (o header chega decodificado em latin-1 pelo
    # servidor, então `X-API-Key: <bytes UTF-8>` vira str com code points > 127).
    # Esse TypeError subia como 500 num request que deveria ser só 401 — e a
    # API é pública, então qualquer cliente podia disparar 500 à vontade.
    if x_api_key is None or not hmac.compare_digest(
        x_api_key.encode("utf-8"), settings.API_KEY.encode("utf-8")
    ):
        security_logger.warning(
            "auth failed",
            extra={
                "extra_fields": {
                    "request_id": request_id_var.get(),
                    "ip": _client_ip(request),
                    "path": request.url.path,
                }
            },
        )
        raise HTTPException(status_code=401, detail="X-API-Key inválida ou ausente")


_WINDOW_SECONDS = 60.0
_hits: dict[str, list[float]] = defaultdict(list)

# Teto de IPs distintos rastreados pelo rate-limit em memória. A API é pública
# (Cloud Run, sem auth por padrão); sem um limite, cada IP distinto que fizer
# uma request deixa uma entrada residente pra sempre e o processo cresce sem
# limite. Ao exceder, o bucket mais antigo é expulso (ordem de inserção).
_MAX_RATE_LIMIT_IPS = 10_000


def _reject_rate_limited(client_ip: str, request: Request) -> None:
    """Responde 429 (com Retry-After) e loga o evento no logger app.security."""
    security_logger.warning(
        "rate limit exceeded",
        extra={
            "extra_fields": {
                "request_id": request_id_var.get(),
                "ip": client_ip,
                "path": request.url.path,
            }
        },
    )
    raise HTTPException(
        status_code=429,
        detail="rate limit excedido, tente novamente em instantes",
        headers={"Retry-After": str(int(_WINDOW_SECONDS))},
    )


def _in_memory_rate_limit(client_ip: str) -> bool:
    """Limiter em memória por processo. Retorna True se o limite foi excedido."""
    now = time.monotonic()
    is_new_ip = client_ip not in _hits
    hits = _hits[client_ip]
    cutoff = now - _WINDOW_SECONDS
    while hits and hits[0] < cutoff:
        hits.pop(0)
    if len(hits) >= settings.RATE_LIMIT_PER_MINUTE:
        return True
    if is_new_ip and len(_hits) > _MAX_RATE_LIMIT_IPS:
        # Expulsa o bucket mais antigo (dict preserva ordem de inserção): sem
        # isso, um IP que nunca mais volta deixa entrada residente pra sempre
        # e a memória cresce sem limite na API pública.
        _hits.pop(next(iter(_hits)), None)
    hits.append(now)
    return False


async def _shared_rate_limit_exceeded(client_ip: str) -> bool | None:
    """Rate limit compartilhado via Redis (janela fixa). None = desligado/indisponível.

    Com >1 worker/réplica, o limiter em memória por processo não soma os
    contadores; este é compartilhado (contadores no Redis). Se o Redis cair,
    devolve None e o chamador usa o limiter local.
    """
    client = _get_redis()
    if client is None:
        return None
    key = f"ratelimit:{client_ip}"
    window = int(_WINDOW_SECONDS)
    try:
        # A chave nasce COM TTL, no mesmo MULTI do INCR. Antes era
        # `INCR` + `EXPIRE` separados: se a conexão caísse (ou o processo
        # morresse num deploy) entre os dois, o contador ficava sem TTL e o
        # `INCR` seguinte só somava — o IP ficava bloqueado para SEMPRE, sem
        # nada que o fizesse expirar. `SET ... EX ... NX` é atômico com o
        # `INCR` e não reescreve o contador de quem já existe (a janela fixa
        # continua a mesma: o TTL é definido na criação, não renovado a cada
        # request).
        async with client.pipeline(transaction=True) as pipe:
            pipe.set(key, 0, ex=window, nx=True)
            pipe.incr(key)
            pipe.ttl(key)
            _, count, ttl = await pipe.execute()
    except RedisError:
        security_logger.warning(
            "rate_limit_redis_unavailable", extra={"extra_fields": {"ip": client_ip}}
        )
        return None
    if int(ttl) < 0:
        # Chave órfã sem TTL (criada pela versão anterior, ou restaurada de um
        # backup sem expiração): repara em vez de deixar o IP preso. Só acontece
        # no caminho anômalo — o caminho normal já sai daqui com TTL.
        try:
            await client.expire(key, window)
        except RedisError:
            security_logger.warning(
                "rate_limit_ttl_repair_failed", extra={"extra_fields": {"ip": client_ip}}
            )
    return int(count) > settings.RATE_LIMIT_PER_MINUTE


async def rate_limit(request: Request) -> None:
    """Limita requests/minuto por IP (settings.RATE_LIMIT_PER_MINUTE).

    Usa o limiter compartilhado (Redis) quando REDIS_URL está configurada —
    contadores somados entre workers/réplicas. Sem Redis (ou se ele cair), cai
    no limiter em memória por processo (best-effort local).
    """
    client_ip = _client_ip(request)
    shared = await _shared_rate_limit_exceeded(client_ip)
    exceeded = _in_memory_rate_limit(client_ip) if shared is None else shared
    if exceeded:
        _reject_rate_limited(client_ip, request)
