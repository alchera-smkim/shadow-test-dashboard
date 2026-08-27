FROM python:3.12-slim

#tzdata 라이브러리 설치
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backup_images.py repair_zip.py ./

ENTRYPOINT ["python", "/app/backup_images.py"]
