# Stage 1: Build React + Vite production frontend
FROM node:22-alpine AS frontend-builder
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# Stage 2: Lean Python FastAPI/Uvicorn production runtime (NO docker CLI / NO docker.sock — P0-3)
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POLYHUB_EXEC_MODE=local \
    POLYHUB_PROD_MODE=1 \
    FORWARDED_ALLOW_IPS=127.0.0.1,172.28.0.2

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY collector ./collector
COPY bots_registry.json run_server.py ./
COPY --from=frontend-builder /frontend/dist ./frontend/dist

RUN mkdir -p /app/data

EXPOSE 8081

CMD ["sh", "-c", "exec uvicorn backend.app:app --host 0.0.0.0 --port 8081 --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1,172.28.0.2}\""]
