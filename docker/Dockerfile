FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    perl \
    gpac \
    curl \
    ca-certificates \
    python3 \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /usr/local/exiftool \
    && curl -fsSL https://codeload.github.com/exiftool/exiftool/tar.gz/refs/tags/13.66 \
       | tar -xz --strip-components=1 -C /usr/local/exiftool \
    && ln -s /usr/local/exiftool/exiftool /usr/local/bin/exiftool \
    && mkdir -p /tmp/dovi \
    && curl -fsSL https://github.com/quietvoid/dovi_tool/releases/download/2.3.4/dovi_tool-2.3.4-x86_64-unknown-linux-musl.tar.gz \
       | tar -xz -C /tmp/dovi \
    && install -m 0755 "$(find /tmp/dovi -name dovi_tool -type f | head -n 1)" /usr/local/bin/dovi_tool \
    && rm -rf /tmp/dovi

COPY encode.py /usr/local/bin/encode.py
COPY test_encode.py smoke_test.py /tmp/
RUN PYTHONPATH=/usr/local/bin python3 -B -m unittest discover -s /tmp -p 'test_*.py' -v \
    && python3 -B /tmp/smoke_test.py \
    && rm -f /tmp/test_encode.py /tmp/smoke_test.py
