FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    INTERVIEW_BANK_DATA=/app/local-data/app \
    TZ=Asia/Shanghai

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1 tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY backend/ /app/backend/
RUN python -m pip install --no-cache-dir /app/backend \
    && useradd --create-home --uid 10001 app \
    && mkdir -p /app/local-data/app /app/local-data/models \
    && chown -R app:app /app/local-data

WORKDIR /app/backend
USER app
EXPOSE 8765

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
