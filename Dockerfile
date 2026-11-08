FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir yt-dlp deno

WORKDIR /app
COPY app.py network.py media_source.py playout.py index.html ./
COPY assets/ ./assets/

ENV PYTHONUNBUFFERED=1
EXPOSE 7730
CMD ["python", "app.py"]
