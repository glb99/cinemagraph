# Isolated service -- never installed into cinemagraph's own venv/image.
# CPU-capable by default (torch's PyPI wheel); for real GPU use, swap the
# base image / torch install for a CUDA-matched build, same as any other
# torch project (see ACE-Step's own Dockerfile for a GPU-oriented example).
#
# Build context is the repo root (see docker-compose.yml), not this
# directory, so this Dockerfile can also reach ../satellite-runtime/ --
# the shared model-lifecycle toolkit this service depends on (see
# satellite-runtime's own docstring for why that dependency is allowed at
# all under docs/DESIGN.md sec 3.3). Installed before this service's own
# pyproject.toml so pip finds it already satisfied rather than trying (and
# failing) to fetch "satellite-runtime" from PyPI.
FROM python:3.11-slim

WORKDIR /app

COPY satellite-runtime/ /satellite-runtime/
RUN pip install --no-cache-dir /satellite-runtime

COPY clipseg/pyproject.toml clipseg/app.py ./
RUN pip install --no-cache-dir .

# Model weights download from the HF Hub on first request (or at container
# start, since load happens in a startup hook) and are cached in this
# volume across restarts -- mount it, or every restart re-downloads.
ENV HF_HOME=/cache/huggingface
VOLUME ["/cache"]

EXPOSE 8004
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8004"]
