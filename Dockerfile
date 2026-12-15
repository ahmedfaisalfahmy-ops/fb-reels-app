FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PORT=10000 DATA_DIR=/data PYTHONUNBUFFERED=1
EXPOSE 10000
CMD gunicorn -w 1 --threads 16 --timeout 180 -b 0.0.0.0:$PORT app:app
