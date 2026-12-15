FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies first for Docker layer caching
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY shared ./shared
COPY src ./src
COPY bot_poly_copy.py scanner.py config.json ./

RUN mkdir -p /app/data

CMD ["python", "bot_poly_copy.py"]
