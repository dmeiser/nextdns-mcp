# NextDNS MCP Server

A Model Context Protocol (MCP) server that exposes the NextDNS API as tools for AI assistants and other MCP clients. Use it via Docker or run it locally with Python/uv.

## What you can do
- Manage profiles (create, read, update, delete)
- Test DNS resolution through your profiles with DNS-over-HTTPS (DoH)
- Inspect logs and analytics
- Configure security, privacy, and parental controls

## Runtimes
- Docker CLI (stdin/stdout container)
- Local (Python 3.12+ with uv)

## Quick links
- Getting Started: [getting-started.md](getting-started.md)
- Configuration Reference: [configuration.md](configuration.md)
- Usage and Examples: [usage.md](usage.md)
- Migrating from 3.x: [migration.md](migration.md)
- Safety Guidelines: [safety.md](safety.md)
- Generative UI trusted-host contract: [generative-ui.md](generative-ui.md)
- Troubleshooting: [troubleshooting.md](troubleshooting.md)
- FAQ: [faq.md](faq.md)
- Architecture decision records:
  - [ADR 0001 — OpenAPI-generated tools and input validation](architecture/0001-openapi-spec-generated-tools.md)
  - [ADR 0002 — Opt-in generative UI: hermetic sandbox and wire contract](architecture/0002-generative-ui-opt-in-provider.md)
  - [ADR 0003 — Progressive tool disclosure and call logging](architecture/0003-bm25-progressive-tool-disclosure.md)
  - [ADR 0004 — Per-server resources, configuration, and client lifecycle](architecture/0004-lazy-singletons-and-server-lifespan.md)
  - [ADR 0005 — Curated FastMCP Apps and dashboard boundaries](architecture/0005-curated-fastmcp-apps.md)
  - [ADR 0006 — Two base-image channels: floating nightly, pinned releases](architecture/0006-base-image-channels.md)
  - [ADR 0007 — Rolling channel is non-reproducible by design; releases MUST be reproducible](architecture/0007-rolling-channel-non-reproducible.md)
  - [ADR 0008 — Exact upstream pins and public integration seams](architecture/0008-upstream-integration-compatibility-surface.md)
  - [ADR 0009 — Readiness probes upstream without disclosing credential validity](architecture/0009-readiness-probe-disclosure.md)
  - [ADR 0010 — Fail-closed transport and typed tool errors](architecture/0010-fail-closed-transport-and-typed-errors.md)
  - [ADR 0011 — Deterministic quality and performance gates](architecture/0011-deterministic-gates.md)

## Requirements
- NextDNS API key from https://my.nextdns.io/account
- Internet access to api.nextdns.io and dns.nextdns.io

## Notes
- MCP servers use stdio by default; the Docker container reads/writes on stdin/stdout. A streamable-HTTP transport is also supported - see the README's HTTP Transport section and [Configuration](configuration.md).
- Write operations can be restricted or fully disabled; see [Configuration](configuration.md) and [Safety](safety.md).
