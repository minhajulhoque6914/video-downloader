FROM python:3.12-slim

# ffmpeg is needed to merge video+audio and to make MP3s
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl unzip git \
    && rm -rf /var/lib/apt/lists/*

# Deno: JS runtime yt-dlp uses to solve YouTube player challenges,
# and to run the bgutil PO-token provider server below.
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh

# bgutil PO-token provider: YouTube blocks many datacenter IPs without a
# proof-of-origin token. The server runs on 127.0.0.1:4416 inside this
# container; the pip plugin (requirements.txt) talks to it automatically.
RUN git clone --single-branch --branch 2.0.2 \
        https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server \
    && deno install --allow-scripts=npm:canvas --frozen

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

# Hugging Face Spaces uses port 7860; Render sets $PORT itself.
ENV PORT=7860
EXPOSE 7860

CMD ["sh", "-c", "(cd /opt/bgutil/server/node_modules && deno run --allow-env --allow-net --allow-ffi=. --allow-read=. ../src/main.ts > /tmp/bgutil.log 2>&1 &); exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-7860}"]
