ARG BASE_IMAGE=python:3.13-slim
FROM ${BASE_IMAGE}
ARG DEBIAN_MIRROR
RUN if [ -n "$DEBIAN_MIRROR" ]; then sed -i "s|http://deb.debian.org|$DEBIAN_MIRROR|g" /etc/apt/sources.list.d/debian.sources; fi \
 && apt-get update && apt-get install -y --no-install-recommends git fonts-noto-cjk libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /build/requirements.txt
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -r /build/requirements.txt
COPY ops/compose/socket_server.py /runner.py
ENV PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["python","-B","/runner.py"]
