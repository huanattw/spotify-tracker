# syntax=docker/dockerfile:1
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/app.py /app/app.py
RUN chmod +x /app/app.py

EXPOSE 8080

VOLUME ["/data"]

ENV DB_PATH=/data/spotify_plays.db
ENV CREDS_PATH=/data/creds.json
ENV POLL_INTERVAL_SEC=10
ENV BIND_HOST=0.0.0.0
ENV BIND_PORT=8080

CMD ["python", "/app/app.py"]
