FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY bot_poly_news.py config.json feeds.json ./

RUN mkdir -p /app/data /app/secrets

CMD ["python", "bot_poly_news.py"]
