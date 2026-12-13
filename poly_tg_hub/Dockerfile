FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY tests ./tests
COPY bot_poly_tg_hub.py config.json pytest.ini ./

RUN mkdir -p /app/data

CMD ["python", "bot_poly_tg_hub.py"]
