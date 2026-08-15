FROM python:3.12-slim-bookworm

# ffmpeg (Debian bookworm ships ffmpeg built with libsrt) + ffprobe
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg ca-certificates curl && \
    rm -rf /var/lib/apt/lists/*

# TSDuck has no apt repo; install the pre-built .deb from GitHub releases.
# Use the debian12 build to match the bookworm base.
ARG TSDUCK_VERSION=3.39-3956
RUN ARCH=$(dpkg --print-architecture | sed 's/x86_64/amd64/') && \
    curl -fsSL -o /tmp/tsduck.deb \
      "https://github.com/tsduck/tsduck/releases/download/v${TSDUCK_VERSION}/tsduck_${TSDUCK_VERSION}.debian12_${ARCH}.deb" && \
    apt-get update && apt-get install -y --no-install-recommends /tmp/tsduck.deb && \
    rm -f /tmp/tsduck.deb && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pyyaml==6.0.2

WORKDIR /app
COPY playr.py /app/playr.py
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# Media folder is mounted here. config.yaml + videos live in it.
ENV PLAYR_MEDIA=/media \
    PLAYR_CONFIG=config.yaml

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD pgrep -x ffmpeg >/dev/null || exit 1

EXPOSE 6666/udp

CMD ["/app/entrypoint.sh"]
