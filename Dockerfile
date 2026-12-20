# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/opt/mr-guard \
    XDG_CACHE_HOME=/opt/cache

WORKDIR /opt/mr-guard
COPY ci/requirements.txt .
RUN python -m pip install -r requirements.txt

COPY config ./config
COPY core ./core

# Список грамматик берём из анализатора. Для Python используется встроенный ast.
RUN python -c "from core.index import LANGUAGES; from tree_sitter_language_pack import Pack; Pack.new().download(sorted(LANGUAGES))" \
 && chmod -R a+rX /opt/cache

# Проверяем, что все парсеры доступны без скачивания. Тесты остаются за пределами образа.
RUN --network=none --mount=type=bind,source=tests,target=/opt/tests \
    python -c "from core.index import LANGUAGES; from tree_sitter_language_pack import Pack; p = Pack.new(); [p.parser(lang) for lang in sorted(LANGUAGES)]" \
 && python -P -m unittest discover -s /opt/tests -b

# Общий образ для API и воркеров. Воркер запускается своей командой в Compose.
FROM base AS server
COPY api/requirements.txt ./api/requirements.txt
RUN python -m pip install -r api/requirements.txt

COPY api ./api
COPY storage ./storage
COPY workers ./workers
ENV DATA_DIR=/app/data

RUN python -c "from api.server import app; import workers.worker, workers.tasks"
CMD ["python", "-m", "uvicorn", "api.server:app", "--host", "0.0.0.0", "--port", "8000"]

# По умолчанию собираем образ для GitLab CI.
FROM base AS ci
CMD ["python", "-P", "-m", "core.ci", "check"]
