# Stage 1: Build React + Vite production frontend
FROM node:22-alpine AS frontend-builder
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# Stage 2: Official static Docker CLI binary (for read-only container telemetry & explicit bot restarts)
FROM docker:27-cli AS docker-cli

# Stage 3: Lean Python FastAPI/Uvicorn production runtime
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POLYHUB_EXEC_MODE=local \
    POLYHUB_PROD_MODE=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY backend ./backend
COPY collector ./collector
COPY bots_registry.json run_server.py ./
COPY --from=frontend-builder /frontend/dist ./frontend/dist

RUN mkdir -p /app/data

EXPOSE 8081

CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8081", "--proxy-headers", "--forwarded-allow-ips=*"]
