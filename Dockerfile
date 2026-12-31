# API image, also usable as a Nebius Serverless Job.
# `--target sandbox` builds the small toolchain image that SANDBOX=docker runs repo code in.
FROM rust:1-slim AS sandbox
RUN apt-get update && apt-get install -y --no-install-recommends gcc g++ make pkg-config \
    && rm -rf /var/lib/apt/lists/*

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      git ca-certificates gcc g++ make pkg-config \
    && rm -rf /var/lib/apt/lists/*
COPY --from=sandbox /usr/local/rustup /usr/local/rustup
COPY --from=sandbox /usr/local/cargo/bin /usr/local/cargo/bin
ENV RUSTUP_HOME=/usr/local/rustup PATH="/usr/local/cargo/bin:${PATH}"

WORKDIR /app
COPY pyproject.toml ./
COPY backend ./backend
COPY examples ./examples
RUN pip install --no-cache-dir -e . && useradd --create-home app
# Not root: SANDBOX=local relies on this to keep the API keys away from repo code.
USER app
ENV SANDBOX=local WORKDIR=/tmp/polyglot
EXPOSE 8000
CMD ["uvicorn", "polyglot.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
