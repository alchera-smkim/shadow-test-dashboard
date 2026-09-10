FROM python:3.12-slim

#tzdata 라이브러리 설치
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY scripts/backup/ ./scripts/backup/

ENTRYPOINT ["python", "/app/scripts/backup/backup_images.py"]
