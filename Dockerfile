FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr tesseract-ocr-chi-sim && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/media-subscriptions
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
COPY subscriptions ./subscriptions
RUN chmod -R a+rX ./subscriptions

ENTRYPOINT [".venv/bin/uvicorn","subscriptions.app:app","--host","0.0.0.0","--port","8879"]
