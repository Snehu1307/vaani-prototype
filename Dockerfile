# VAANI edge image: llama.cpp (ARM64, CPU) + Python 3.12 runtime for ingest / query brain / UI.
# Same image runs on a Raspberry Pi 5 (aarch64) and on any ARM64 VM (Graviton, QEMU, Docker on Apple silicon).
FROM ghcr.io/ggml-org/llama.cpp:server
COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_NO_CACHE=1 VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH
COPY requirements.txt /opt/vaani/requirements.txt
RUN uv venv -q -p 3.12 /opt/venv && uv pip install -q -r /opt/vaani/requirements.txt
WORKDIR /opt/vaani
COPY vaani /opt/vaani/vaani
COPY eval /opt/vaani/eval
COPY scripts /opt/vaani/scripts
ENV VAANI_DATA=/data VAANI_MODELS=/opt/vaani/models PYTHONUNBUFFERED=1 LD_LIBRARY_PATH=/app
ENTRYPOINT ["/bin/bash", "/opt/vaani/scripts/entrypoint.sh"]
CMD ["serve"]
