FROM python:3.12-slim

# ffmpeg: joins YouTube video+audio, makes MP3s, reads video sizes (ffprobe)
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

# Instagram/YouTube change often and yt-dlp/gallery-dl ship fixes quickly:
# update them on every start (a Redeploy/Restart on Railway = latest versions).
CMD ["sh", "-c", "pip install --no-cache-dir -q -U 'yt-dlp[default]' gallery-dl || true; exec python bot.py"]
