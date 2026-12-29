# The screen is built here and only its static files go into the image: no Node in production.
FROM node:22-slim AS ui
WORKDIR /ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY ui ./
RUN npm run build

# The support example (make support). Built only when asked for: the gateway needs neither LangGraph nor an embedding model.
FROM python:3.12-slim AS support
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 FASTEMBED_CACHE_PATH=/models
WORKDIR /srv
COPY requirements-support.lock ./
RUN pip install --require-hashes -r requirements-support.lock
# The embedding model (about 220 MB) becomes part of the image, so the container starts without the internet.
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2')"
COPY app ./app
COPY support ./support
RUN chmod -R a+rX /srv && useradd --system --uid 10001 hookdrill
USER hookdrill
EXPOSE 9200
CMD ["python", "-m", "support.service"]

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv
# Dependencies first: this layer is reused until requirements.lock changes.
COPY requirements.lock ./
RUN pip install --require-hashes -r requirements.lock
COPY pyproject.toml README.md ./
COPY app ./app
RUN pip install --no-deps . && useradd --system --uid 10001 hookdrill
COPY --from=ui /ui/dist ./ui/dist
# With a strict umask (077) a clone is readable only by its owner, and COPY keeps that.
RUN chmod -R a+rX /srv
USER hookdrill
EXPOSE 8000 9100
# API by default, one process per container; the worker service overrides the command.
CMD ["uvicorn", "app.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--timeout-keep-alive", "75", \
     "--ws-ping-interval", "10", "--ws-ping-timeout", "10", "--ws-max-size", "65536"]
