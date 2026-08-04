FROM python:3.12-slim

# TZ=Asia/Seoul 이 실제로 해석되려면 tzdata 가 있어야 한다(slim 에는 없음).
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backup_images.py .

# 스케줄은 스크립트 안(APScheduler)에 있다. 인자 없이 뜨면 1회 실행 후 종료,
# --schedule 03:00 을 주면 상주. compose 의 command 가 이걸 정한다.
ENTRYPOINT ["python", "/app/backup_images.py"]
