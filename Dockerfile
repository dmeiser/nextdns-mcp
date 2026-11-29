# Multi-stage build for a lean final image

# 1. Builder stage: Install dependencies
# The base image is pinned by digest, not only by tag, so a build can't resolve
# different bytes than the ones CI verified; the tag stays to name the pin.
FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928 AS builder

# The image carries exactly the pinned base's package set: no build-time
# `apt-get upgrade`, which would make the result depend on the mirrors that day.

# Set working directory
WORKDIR /app

# Install uv, pinned to the same release and digest as the Alpine variant
COPY --from=ghcr.io/astral-sh/uv:0.11.24@sha256:99ea34acedc870ba4ad11a1f540a1c04267c9f30aadc465a94406f52dfda2c36 /uv /usr/local/bin/uv

# Copy only the dependency files: the export and install below read nothing else,
# so src/ stays out of the builder and its dependency layer cache
COPY pyproject.toml uv.lock ./

# Install dependencies into a version-independent directory
# --frozen: use exact versions from uv.lock without updating
# --no-dev: exclude development dependencies
# --no-emit-project: skip installing nextdns-mcp itself; the runtime stage copies
#   src/ onto PYTHONPATH directly
# Installing into /install keeps the layout free of a python3.x path component, so
# the runtime stage never has to name the builder's Python minor version.
RUN uv export --frozen --no-dev --no-emit-project --output-file /tmp/requirements.txt && \
    uv pip install --target /install --requirement /tmp/requirements.txt

# Deno runtime required by Prefab's sandbox when NEXTDNS_GENERATIVE_UI=on.
# Installed in the builder stage only, so curl/unzip never reach the runtime image.
# `.dvmrc` is the single Deno release selected by the image and CI. Copy it only
# immediately before this RUN so changing the Deno release cannot invalidate the
# unrelated dependency-install layer above. The versioned release archive is
# downloaded and verified against a pinned SHA256 for the build architecture
# before extraction; the resulting binary is copied out via COPY --from=builder
# below.
COPY .dvmrc ./
ARG DENO_VERSION_FILE=.dvmrc
ARG DENO_X86_64_SHA256=aef56590931e785af10bdab2077a2a01344b620c78b7086b88ebca73962ef25d
ARG DENO_AARCH64_SHA256=d2b99d1c072cab6ec8ececda1a1bd5889a9ea5217fafd9a9a9f5b0e56ef5e9cd
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl unzip \
    && DENO_VERSION="$(tr -d '[:space:]' <"$DENO_VERSION_FILE")" \
    && printf '%s\n' "$DENO_VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' \
    && case "$(uname -m)" in \
         x86_64) DENO_ARCH=x86_64; DENO_SHA256="${DENO_X86_64_SHA256}" ;; \
         aarch64) DENO_ARCH=aarch64; DENO_SHA256="${DENO_AARCH64_SHA256}" ;; \
         *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;; \
       esac \
    && curl -fsSL "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-${DENO_ARCH}-unknown-linux-gnu.zip" -o /tmp/deno.zip \
    && echo "${DENO_SHA256}  /tmp/deno.zip" | sha256sum -c - \
    && mkdir /deno && unzip -q /tmp/deno.zip -d /deno \
    && chmod +x /deno/deno \
    && rm -f /tmp/deno.zip && rm -rf /var/lib/apt/lists/*

# 2. Final stage: Create the runtime image
# Pinned to the same base image digest as the builder stage.
FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928

# The image carries exactly the pinned base's package set: no build-time
# `apt-get upgrade`, which would make the result depend on the mirrors that day.

# OCI labels for container metadata
LABEL org.opencontainers.image.title="NextDNS MCP Server"
LABEL org.opencontainers.image.description="Model Context Protocol server for NextDNS API"
LABEL org.opencontainers.image.authors="NextDNS MCP Contributors"
LABEL org.opencontainers.image.source="https://github.com/dmeiser/nextdns-mcp"
LABEL org.opencontainers.image.documentation="https://github.com/dmeiser/nextdns-mcp/blob/main/README.md"
LABEL org.opencontainers.image.version="4.2.1"
LABEL org.opencontainers.image.licenses="MIT"

# Transport modes:
# - stdio (default): For Claude Desktop, CLI tools
# - http: For network services and web-based clients. The HTTP endpoint has NO
#   built-in authentication. It binds to 127.0.0.1 (loopback-only) by default.
#   To reach it across the network you must explicitly set MCP_HOST to a
#   non-loopback address AND put an authenticating reverse proxy in front of it.
#   Set MCP_TRANSPORT=http, optionally MCP_HOST and MCP_PORT (see README).

# Expose port for HTTP transport mode (optional)
EXPOSE 8000

# Set working directory
WORKDIR /app

# Copy installed packages from the builder stage
COPY --from=builder /install /install

# Copy application code
COPY src/ /app/src/

# Deno runtime required by Prefab's sandbox when NEXTDNS_GENERATIVE_UI=on.
# The binary was downloaded and SHA256-verified in the builder stage, so this
# stage only receives the verified executable and carries no curl or unzip.
COPY --from=builder /deno/deno /usr/local/bin/deno

# Create and switch to a non-root user for security
RUN useradd --create-home appuser
USER appuser

# Set PYTHONPATH to include the dependency install dir and /app/src so Python can
# find the installed packages and the nextdns_mcp module
ENV PYTHONPATH=/install:/app/src \
    PATH=/usr/local/bin:$PATH \
    FASTMCP_CHECK_FOR_UPDATES=off \
    FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto \
    PREFAB_BUNDLED_RENDERER=1

# Command to run the application
CMD ["python", "-m", "nextdns_mcp.server"]
