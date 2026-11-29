FROM python:3.14-slim

WORKDIR /app

# gcc to compile TgCrypto
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc python3-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Playwright Chromium for the filecrypt captcha. Optional: adds ~700 MB
# and on a headless server the captcha can't be solved anyway.
#   docker build --build-arg INSTALL_BROWSER=true -t debrid-bot .
ARG INSTALL_BROWSER=false
RUN if [ "$INSTALL_BROWSER" = "true" ]; then playwright install --with-deps chromium; fi

# Optional yt-dlp (YouTube/Vimeo/…). Set YTDLP=true in the .env.
# ffmpeg allows merging video+audio. Example:
#   docker build --build-arg INSTALL_YTDLP=true -t debrid-bot .
ARG INSTALL_YTDLP=false
RUN if [ "$INSTALL_YTDLP" = "true" ]; then \
      apt-get update \
      && apt-get install -y --no-install-recommends ffmpeg \
      && rm -rf /var/lib/apt/lists/* \
      && pip install --no-cache-dir yt-dlp; \
    fi

COPY . .

# link relay port (LINK_PROXY)
EXPOSE 8845

VOLUME ["/app/downloads"]

CMD ["python", "main.py"]
