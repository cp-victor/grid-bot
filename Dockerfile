FROM node:24-alpine AS frontend-build

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GRID_BOT_STATE_PATH=/app/var/runtime-state.json \
    GRID_BOT_LOG_PATH=/app/var/grid-bot.log \
    GRID_BOT_FRONTEND_DIST=/app/frontend/dist

WORKDIR /app
RUN useradd --create-home --uid 10001 gridbot
COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install --no-cache-dir .
COPY --from=frontend-build /build/frontend/dist ./frontend/dist
RUN mkdir -p /app/var && chown -R gridbot:gridbot /app

USER gridbot
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; port=os.getenv('PORT', '8000'); urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=3)"

CMD ["sh", "-c", "exec uvicorn grid_bot.webapp:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
