FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    DISPLAY=:0 \
    SCREEN_WIDTH=1600 \
    SCREEN_HEIGHT=900 \
    SCREEN_DEPTH=24

RUN apt-get update \
    && apt-get install --no-install-recommends -y \
        fluxbox \
        libgl1 \
        libglib2.0-0 \
        novnc \
        python3-tk \
        websockify \
        x11-utils \
        x11vnc \
        xvfb \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x /app/docker-entrypoint.sh \
    && mkdir -p /data

EXPOSE 6080
VOLUME ["/data"]

ENTRYPOINT ["/app/docker-entrypoint.sh"]
