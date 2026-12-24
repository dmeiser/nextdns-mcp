# NextDNS MCP Server

A Model Context Protocol (MCP) server for the NextDNS API, built with FastMCP and generated from a bundled OpenAPI document.

## Overview

This project provides an MCP server that exposes NextDNS API operations as tools that can be used by AI assistants and other MCP clients. The bundled OpenAPI document is the tool contract: the server generates one tool per operation in it, named for the operation itself (`getAllowlist`, `addToDenylist`, `getAnalyticsDevices`) and taking that endpoint's own arguments, plus the three composite tools — `overviewDashboard`, `plotAnalytics`, and `dohLookup`.

By default the server discloses tools progressively: `tools/list` lists
`overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool`, and `search_tools`
finds the remaining operations by query; a zero-hit query returns compact guidance
under 2 KiB instead of a catalog dump. All tools stay callable by exact name; the
listing changes, not access. Set `NEXTDNS_TOOL_SEARCH=off` to advertise the full catalog
in `tools/list` instead (see [configuration](docs/configuration.md)).

## Features

- **One tool per API operation** — 78 tools named for the operation itself, each taking that endpoint's own arguments, so the name says what the call does and there is no operation argument to choose
- **Progressive tool disclosure** — by default `tools/list` exposes `overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool`, and `search_tools` finds the other operations; `NEXTDNS_TOOL_SEARCH=off` advertises the full catalog
- **Profile Management**: Full CRUD operations - create, read, update, and delete profiles
- **Profile Access Control**: Fine-grained read/write restrictions per profile, read-only mode, and a protected-profile denylist that refuses writes to named profiles even under `ALL`
- **Interactive Dashboards & Analytics**: Native Prefab UI dashboards (`overviewDashboard`) and interactive area charts (`plotAnalytics`) whose view toggles switch client-side through `Rx` state with zero server calls, plus read-only app callbacks (`refreshDashboardSection`, `domainLookup`) and comprehensive DNS query analytics and statistics
- **Generative UI (Beta)**: Optional runtime rendering provider (`NEXTDNS_GENERATIVE_UI=on`) allowing host clients to dynamically author ad-hoc Prefab UI layouts
- **DNS-over-HTTPS Testing**: Perform DoH lookups to test DNS resolution through profiles
- **Settings Configuration**: Comprehensive settings management including logs, block page, and performance
- **Logs**: Query log retrieval, download, and clearing
- **Content Lists**: Manage denylist, allowlist, privacy blocklists, native tracking, security TLDs, and parental control
- **Security**: Complete security settings and TLD blocking configuration
- **Privacy**: Privacy settings, blocklists, and native tracking protection management
- **Parental Control**: Settings management with safe search and YouTube restrictions
- **OpenAPI document as the tool contract**: The bundled [nextdns-openapi.yaml](src/nextdns_mcp/nextdns-openapi.yaml) generates every published tool and drives the validation tooling
- **Docker Support**: Containerized deployment with proper OCI labels
- **Safety Mechanisms**: Write operation protections and validation

## Documentation

Complete documentation can be found in [docs/index.md](docs/index.md).

## 4.0.0 upgrade notes

- **One tool per operation.** The grouped tools of 3.x are gone. Every published tool is
  one operation of the bundled document, named for its `operationId`, taking that
  endpoint's own arguments; there is no operation to choose, and the three composite
  operations (`overviewDashboard`, `plotAnalytics`, `dohLookup`) are named for what they do.
- **Disclosure is on by default.** `NEXTDNS_TOOL_SEARCH` defaults to `bm25`, so
  `tools/list` answers with `overviewDashboard`, `plotAnalytics`, `search_tools`, and
  `call_tool`. A client that expects every tool in the listing needs `NEXTDNS_TOOL_SEARCH=off`.
- **Two error codes are gone.** `UNSUPPORTED_OPERATION` and `UNSUPPORTED_PARAMETER` were
  removed with the grouped surface. Removed operations are not published as tools, and a rejected argument value answers
  `invalid_argument` (or `missing_required_argument` when a required one is absent) while
  an upstream refusal answers `http_error` with the upstream error document. Extra
  top-level arguments are not an error at all: they are dropped and named back in
  `ignored_arguments`. Client code branching on the removed names should branch on these.
- **Write scope has three independent knobs.** `NEXTDNS_READ_ONLY` denies every write,
  `NEXTDNS_WRITABLE_PROFILES` scopes which profiles are writable (`ALL` drops the
  scoping), and `NEXTDNS_PROTECTED_PROFILES` denies writes to the profiles it lists even
  under `ALL` — reads of them are unaffected. See [safety.md](docs/safety.md).

## Quick Start

### Prerequisites

- Python 3.12+
- uv (for development)
- Docker (for containerized deployment)
- NextDNS API key ([get one here](https://my.nextdns.io/account))

### Configuration

1. Copy the `.env.example` file to `.env`:
   ```bash
   cp .env.example .env
   ```

2. Edit `.env` and set your NextDNS API key:
   ```env
   NEXTDNS_API_KEY=your_api_key_here
   NEXTDNS_DEFAULT_PROFILE=your_profile_id  # Optional; default profile for tools when profile_id is omitted

   # Optional: Profile access control (see docs/configuration.md).
   # There is no separate test-profile variable for writes: list a dedicated
   # sandbox profile in NEXTDNS_WRITABLE_PROFILES, or block writes entirely
   # with NEXTDNS_READ_ONLY.
   # NEXTDNS_READABLE_PROFILES=profile1,profile2
   # NEXTDNS_WRITABLE_PROFILES=test_profile
   # NEXTDNS_READ_ONLY=false
   ```

   `NEXTDNS_DEFAULT_PROFILE` supplies `profile_id` for any profile-scoped tool when
   `profile_id` is omitted or blank; an explicit `profile_id` always takes precedence.

### Running with Docker

1. Build the Docker image:
   ```bash
   docker build -t nextdns-mcp:latest .
   ```

2. Run the container with environment variables:

   **Option A: Direct environment variables (simple)**
   ```bash
   docker run -i --rm \
     -e NEXTDNS_API_KEY=your_api_key_here \
     -e NEXTDNS_DEFAULT_PROFILE=your_profile_id \
     nextdns-mcp:latest
   ```

   **Option B: Docker secrets (recommended for production)**
   ```bash
   # Create secret
   echo "your_api_key_here" | docker secret create nextdns_api_key -

   # Run with Docker Swarm
   docker service create \
     --name nextdns-mcp \
     --secret nextdns_api_key \
     -e NEXTDNS_API_KEY_FILE=/run/secrets/nextdns_api_key \
     nextdns-mcp:latest
   ```

   Or for non-swarm (using mounted file):
   ```bash
   # Create a secret file
   echo "your_api_key_here" > /tmp/api_key.txt
   chmod 600 /tmp/api_key.txt

   # Run with mounted secret
   docker run -i --rm \
     -v /tmp/api_key.txt:/run/secrets/nextdns_api_key:ro \
     -e NEXTDNS_API_KEY_FILE=/run/secrets/nextdns_api_key \
     nextdns-mcp:latest
   ```

   **Option C: Environment file (development)**
   ```bash
   docker run -i --rm \
     --env-file .env \
     nextdns-mcp:latest
   ```

   Note: the commands above use stdio (standard input/output), the default transport. For the opt-in streamable-HTTP transport, see [HTTP Transport](#http-transport-network-access) below.

   **Alpine variant**

   An Alpine Linux image is also available. To build it locally, use `Dockerfile.alpine`:

   ```bash
   docker build -f Dockerfile.alpine -t nextdns-mcp:alpine .
   ```

   The published Alpine tags use the `-alpine` suffix (e.g. `nextdns-mcp:alpine`, `nextdns-mcp:2.0-alpine`). The `python:3.15-slim` image remains the recommended default.

### Running Locally (Development)

1. Install dependencies:
   ```bash
   uv sync
   ```

2. Run the server:
   ```bash
   uv run python -m nextdns_mcp.server
   ```

## HTTP Transport (network access)

By default the server uses **stdio**, which is what MCP clients (Claude Desktop, CLI tools) expect. You can switch to a **streamable-HTTP** transport for network-based clients, but the HTTP endpoint has **no built-in authentication**.

| Variable | Default | Description |
|----------|---------|-------------|
| `MCP_TRANSPORT` | `stdio` | Set to `http` to serve over streamable-HTTP. Any other value fails startup; see [configuration](docs/configuration.md) |
| `MCP_HOST` | `127.0.0.1` | Interface to bind. Loopback-only by default |
| `MCP_PORT` | `8000` | Port to listen on |

Because there is no authentication, the default bind is **loopback-only** (`127.0.0.1`), so the HTTP endpoint is only reachable from the same host. That keeps it off the network, but on its own it does not stop a browser on that host from being tricked into reaching it (DNS rebinding) — the header validation below is what addresses that.

FastMCP's Host/Origin header validation (`FASTMCP_HTTP_HOST_ORIGIN_PROTECTION`, which mitigates DNS rebinding against that unauthenticated endpoint) is **not** enabled by default for application runs, because on a loopback bind it also enforces a Host allowlist and would reject the name your proxy or clients present. Behind a TLS-terminating proxy, enabling it takes three steps: make the server trust that proxy's forwarded headers (the `FORWARDED_ALLOW_IPS` environment variable, which defaults to `127.0.0.1` and so already covers a same-host proxy — set it to the proxy's address otherwise, and never to `*`), then set the public host in `FASTMCP_HTTP_ALLOWED_HOSTS='["mcp.example.com"]'` (a JSON array, not a bare hostname), and only then set `FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto`. Skipping the allowlist answers `421 Misdirected Request`; skipping the trusted forwarded headers makes the server compare an `http` origin against the browser's `https` `Origin` and answer `403`. See [configuration](docs/configuration.md).

In HTTP mode the server also serves `GET /health`, a readiness check that probes the NextDNS API with the configured key: it returns 200 only when the credentials work, and 503 with exactly `{"status": "error"}` when they do not. Read the server log for the failure class and reason. See the [FAQ](docs/faq.md) and [ADR 0009](docs/architecture/0009-readiness-probe-disclosure.md). HTTP responses are gzip-compressed when the client advertises `Accept-Encoding: gzip`, so the bundled renderer's ~7 MB document transfers in roughly 1.8 MB instead of its full size; A client that declines gzip with `Accept-Encoding: gzip;q=0` gets the full document, and SSE streams and small responses are left uncompressed.

### Binding to a non-loopback interface (explicit opt-in)

To make the endpoint reachable from other hosts you must **explicitly** set `MCP_HOST` to a non-loopback address (e.g. `0.0.0.0` or a specific IP). The server logs a prominent `SECURITY` warning on startup when this happens, because it exposes every tool — and the full reachability of your NextDNS API key — to anyone who can reach the port.

A non-loopback bind is **only** production-suitable when it is fronted by a reverse proxy (or gateway) that provides **authentication and/or TLS**, such that unauthenticated remote callers cannot reach the `/mcp` endpoint. Recommended setup:

- Terminate TLS at the reverse proxy.
- Require authentication (e.g. a shared secret, OAuth2/OIDC, or IP allow-listing) before forwarding to the MCP server.
- Bind the MCP server itself to a private interface or `127.0.0.1` behind the proxy where possible.

```bash
# Loopback-only (default; see the Host/Origin validation note above):
MCP_TRANSPORT=http uv run python -m nextdns_mcp.server

# Non-loopback bind — MUST be placed behind an authenticating reverse proxy:
MCP_TRANSPORT=http MCP_HOST=0.0.0.0 uv run python -m nextdns_mcp.server
```

## Architecture

The bundled OpenAPI document defines the generated tools and their validation. Requests run through the server's access-controlled HTTP client. See [ADR 0001](docs/architecture/0001-openapi-spec-generated-tools.md) for the generation decision, transport ownership, and exceptions.

### Key Components

- `src/nextdns_mcp/nextdns-openapi.yaml`: OpenAPI 3.0 specification for the NextDNS API; a Spectral lint workflow ([openapi-lint.yml](.github/workflows/openapi-lint.yml)) enforces explicit per-operation security declarations via [spectral.yaml](spectral.yaml), runnable locally with `npm ci && npm run lint:openapi`
- `src/nextdns_mcp/server.py`: FastMCP server implementation
- `Dockerfile`: Container definition with OCI labels for container metadata
- `AGENT.md`: Development guidelines and safety rules

### Docker Tags

This project publishes official Docker images with a standardized tagging policy. The default image is based on `python:3.15-slim`; an Alpine Linux variant is also available and tagged with an `-alpine` suffix. The channel and reproducibility decisions are recorded in [ADR 0006](docs/architecture/0006-base-image-channels.md) and [ADR 0007](docs/architecture/0007-rolling-channel-non-reproducible.md).

A merge to `main` publishes tags only when the merged PR carries a release label (`bump-patch`, `bump-minor`, or `bump-major`). A merge whose PR carries the `no-release` label publishes no tags at all — no `latest`, no `alpine`, no short-SHA tag, and no version tag. Those changes reach `:latest` with the next nightly rebuild or the next release merge.

#### Primary (`python:3.15-slim`) tags

- `:latest`: The floating slim tag. It is refreshed when a release merge lands on `main` (building that release commit), by the nightly scheduled rebuild for base-image updates (building the current `main` HEAD, which may include unreleased commits merged after the last release), and by a manual rebuild dispatched from `refs/heads/main` — so the build it points at is not necessarily a release build. A `workflow_dispatch` from any other ref builds without publishing, so it cannot repoint this tag (ADR 0006 Decision 2).
- `:nightly`: Floating tag published only by the nightly scheduled rebuild against the floating base channel (which also upgrades OS packages and installs the newest Deno), so it can advance between release merges.
- `:<major>`: Floating tag for the most recent release build in a given major series (e.g., `:2`). It is updated when a release merge lands on `main` or when a manual rebuild runs from `refs/heads/main`, and is not rebuilt nightly.
- `:<major>.<minor>`: Floating tag for the most recent release build in a given minor series (e.g., `:2.0`). Like `:<major>`, it is updated by release merges and manual rebuilds from `refs/heads/main`, and is not rebuilt nightly.
- `:<major>.<minor>.<patch>`: Tags for specific application releases (e.g., `:2.0.3`). These are intended to be immutable once published via the release workflow. A manual rebuild publishes version tags only from `refs/heads/main`, so a feature-branch rebuild cannot overwrite them.

#### Alpine tags

- `:alpine`: The floating Alpine tag, refreshed by the same three paths as `:latest` — release merges on `main`, nightly rebuilds of current `main` HEAD, and a manual rebuild dispatched from `refs/heads/main` — so the build it points at is not necessarily a release build.
- `:nightly-alpine`: Floating Alpine tag published only by the nightly scheduled rebuild, matching `:nightly`.
- `:<major>-alpine`: Floating tag for the most recent Alpine release build in a major series (e.g., `:2-alpine`).
- `:<major>.<minor>-alpine`: Floating tag for the most recent Alpine release build in a minor series (e.g., `:2.0-alpine`).
- `:<major>.<minor>.<patch>-alpine`: Specific Alpine release tag (e.g., `:2.0.3-alpine`).

In addition to the tags above, each release merge on `main` also publishes a short-SHA tag (e.g., `:06fe963`, `:06fe963-alpine`) that identifies the exact tested image.

Only the nightly floating tags (`:latest`, `:alpine`, `:nightly`, `:nightly-alpine`) are rebuilt regularly to include the latest OS security updates and floating-channel changes. The version-line floating tags (`:<major>`, `:<major>.<minor>` and their `-alpine` counterparts) are rebuilt only on release merges and manual rebuilds from `refs/heads/main`, using the pinned base channel without OS package upgrades. Consumers who require strict version pinning should use the full `:<major>.<minor>.<patch>` or `:<major>.<minor>.<patch>-alpine` tags.

## License

This project is released under the [MIT License](LICENSE).

## Contributing

1. See [AGENT.md](AGENT.md) for contributor guidelines and [the ADRs](docs/architecture/) for architectural decisions.
2. Note that NextDNS does not provide an OpenAPI specification. This is based on their documentation and may not reflect the current state of the API.
