FROM python:3.13-slim-bookworm

LABEL org.opencontainers.image.description="get-crypto-prices"
LABEL org.opencontainers.image.source="https://github.com/CharlesJUDITH/get-crypto-prices"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY templates templates

USER 1000

EXPOSE 8000

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4", "--loop", "uvloop", "--http", "h11", "--backlog", "2048"]
