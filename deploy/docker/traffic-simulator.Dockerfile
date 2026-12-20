# syntax=docker/dockerfile:1
# Live traffic simulator: publishes per-request api-log events to Kafka
# (`synth stream`) so the platform has real-time data end to end.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first (cached layer), then the source.
COPY synthetic-data/pyproject.toml ./pyproject.toml
RUN mkdir -p synthetic_data && touch synthetic_data/__init__.py \
    && pip install --upgrade pip && pip install -e .
COPY synthetic-data/synthetic_data ./synthetic_data

RUN useradd --system --uid 10001 sim
USER sim
EXPOSE 8092

ENTRYPOINT ["synth"]
CMD ["stream"]
