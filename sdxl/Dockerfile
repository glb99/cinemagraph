# Isolated service -- never installed into cinemagraph's own venv/image.
# CPU-capable by default (torch's PyPI wheel); for real GPU use, swap the
# base image / torch install for a CUDA-matched build, same as any other
# torch project (see ACE-Step's own Dockerfile for a GPU-oriented example).
#
# Build context is the repo root (see docker-compose.yml), not this
# directory, so this Dockerfile can also reach ../satellite-runtime/ --
# see clipseg/Dockerfile's comment for the full reasoning, identical here.
FROM python:3.11-slim

WORKDIR /app

COPY satellite-runtime/ /satellite-runtime/
RUN pip install --no-cache-dir /satellite-runtime

COPY sdxl/pyproject.toml sdxl/app.py ./
RUN pip install --no-cache-dir .

# Model weights download from the HF Hub on first request (or at container
# start, since load happens in a startup hook) and are cached in this
# volume across restarts -- mount it, or every restart re-downloads.
ENV HF_HOME=/cache/huggingface
VOLUME ["/cache"]

EXPOSE 8005
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8005"]
