FROM python:3.13-alpine

RUN apk add --no-cache ffmpeg deno fontconfig font-liberation
RUN pip install --no-cache-dir yt-dlp

WORKDIR /app
COPY app.py ./
COPY tvcast/ ./tvcast/
COPY assets/ ./assets/

ENV PYTHONUNBUFFERED=1
EXPOSE 7730
CMD ["python", "app.py"]
