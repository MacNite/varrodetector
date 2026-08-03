FROM python:3.11-slim

# Three mount points, so each can be its own dataset on a NAS:
#   /data    input pictures, saved results, session workspaces
#   /cache   PyTorch and Ultralytics downloads
#   /config  Ultralytics settings
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    VD_DATA_DIR=/data \
    VD_PORT=7860 \
    YOLO_CONFIG_DIR=/config \
    XDG_CACHE_HOME=/cache \
    TORCH_HOME=/cache/torch \
    MPLCONFIGDIR=/cache/matplotlib

RUN apt-get update \
    && apt-get install --no-install-recommends -y libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install the CPU build of PyTorch first: the default wheels carry the CUDA
# runtime and inflate the image by several gigabytes. If that index is not
# reachable the requirements install below pulls the default wheels instead.
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir --index-url ${TORCH_INDEX_URL} torch torchvision \
    || echo "CPU wheels unavailable, falling back to the default PyTorch build"

COPY requirements-web.txt ./
RUN pip install --no-cache-dir -r requirements-web.txt

COPY . .

# input: pictures from the host, results: saved runs, work: session workspaces
RUN mkdir -p /data/input /data/results /data/work /cache /config
VOLUME ["/data", "/cache", "/config"]

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:7860/api/health').read()"

CMD ["python", "web/app.py"]
