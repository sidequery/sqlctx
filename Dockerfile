FROM python:3.12-slim AS builder

# Install build deps for riffq (Rust/maturin) and other native extensions
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    cmake \
    pkg-config \
    libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# riffq publishes no Linux wheels for CPython 3.12 or arm64, so it builds from
# source and needs a Rust toolchain.
COPY --from=rust:1-slim /usr/local/rustup /usr/local/rustup
COPY --from=rust:1-slim /usr/local/cargo /usr/local/cargo
ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# Cache third-party dependencies (especially riffq) separately. Never resolve
# sqlctx or sqlctx-rs from PyPI when building an image from this checkout.
COPY pyproject.toml uv.lock ./
# Bound concurrent LLVM work when compiling riffq's DataFusion dependencies.
ARG RIFFQ_BUILD_JOBS=4
RUN --mount=type=cache,target=/tmp/riffq-target \
    uv export --frozen --no-dev --no-emit-local --output-file /tmp/requirements.txt \
    --extra serve --extra mcp --extra api --extra all-databases > /dev/null \
    && CARGO_BUILD_JOBS=${RIFFQ_BUILD_JOBS} CARGO_TARGET_DIR=/tmp/riffq-target \
       uv pip install --system --no-cache --no-deps --require-hashes -r /tmp/requirements.txt

# Cargo needs all workspace manifests even though only sqlctx-rs is built.
COPY Cargo.toml Cargo.lock ./
COPY crates/ crates/
COPY sqlctx-rs/ sqlctx-rs/
RUN uv tool run --from 'maturin>=1.7,<2' maturin build --locked --release --compatibility linux \
    --manifest-path sqlctx-rs/Cargo.toml --out /tmp/wheels \
    && uv pip install --system --no-cache --no-deps /tmp/wheels/sqlctx_rs-*.whl

COPY README.md LICENSE ./
COPY sqlctx/ sqlctx/
COPY examples/multi_format_demo/ examples/multi_format_demo/
COPY scripts/build_demo_duckdb.py scripts/

RUN uv pip install --system --no-cache --no-sources --no-deps . \
    && uv pip check --system
RUN mkdir -p /app/models
RUN cp -R /app/examples/multi_format_demo/. /app/models/
RUN python /app/scripts/build_demo_duckdb.py

# --- Runtime stage (no build tools) ---
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin/sqlctx /usr/local/bin/sqlctx
RUN python -I -c "import sqlctx_rs; assert callable(sqlctx_rs.compile_with_semantic_input)"

WORKDIR /app

COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

RUN mkdir -p /app/models
COPY --from=builder /app/models/ /app/models/
WORKDIR /app/models

EXPOSE 5433
EXPOSE 4400

ENTRYPOINT ["/docker-entrypoint.sh"]
# Mode is controlled by SQLCTX_MODE env var (serve, mcp, api, both)
