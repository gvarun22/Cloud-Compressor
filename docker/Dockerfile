FROM ubuntu:20.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libimage-exiftool-perl \
    gpac \
    curl \
    ca-certificates \
    python3 \
    && rm -rf /var/lib/apt/lists/*

COPY encode.py /usr/local/bin/encode.py
