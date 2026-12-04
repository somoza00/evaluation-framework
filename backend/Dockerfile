# Pinado por digest (não por tag flutuante como "3.11-slim") — Dependabot
# mantém isso atualizado automaticamente (ver .github/dependabot.yml).
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

# PYTHONUNBUFFERED: sem isto o stdout do processo é bufferizado por bloco
# quando não é um TTY — que é exatamente o caso no Docker e no Cloud Run. O
# efeito aparece no pior momento: o traceback de um crash e os `logger.error`
# (inclusive o do /health, primeiro sinal de banco fora, e o do runner) chegavam
# ao log do serviço atrasados ou não chegavam, então diagnosticar em produção
# dependia de reproduzir localmente.
# PYTHONDONTWRITEBYTECODE: não grava .pyc solto na imagem (o app roda a partir
# do pacote instalado); bytecode extra só engorda o layer.
# São os mesmos dois ENV que os backends irmãos já definem (myown-llm-gateway,
# study-memory-agent).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml .
COPY app/ app/
COPY alembic.ini .
COPY migrations/ migrations/
RUN pip install --no-cache-dir .
COPY entrypoint.sh .
# chmod -R a+rX: COPY preserva o modo dos arquivos de origem — se o
# checkout local tiver permissões restritivas (ex: umask 077 => 600), o
# appuser não-root não consegue nem ler alembic.ini/migrations/*. Normaliza
# tudo pra leitura por todos, independente do estado do filesystem de origem.
RUN chmod +x entrypoint.sh \
    && chmod -R a+rX /app \
    && adduser --system --no-create-home --disabled-password --group appuser
USER appuser
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s --retries=5 \
    CMD python -c "import urllib.request as u; u.urlopen('http://localhost:8001/health', timeout=3)" || exit 1
ENTRYPOINT ["./entrypoint.sh"]
