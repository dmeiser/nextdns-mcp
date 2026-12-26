# NextDNS MCP Server Usage Guide

The server publishes one tool per operation of the bundled OpenAPI document
([nextdns-openapi.yaml](../src/nextdns_mcp/nextdns-openapi.yaml)), plus
composite visual tools (`overviewDashboard`, `plotAnalytics`)
and DNS lookup (`dohLookup`). A tool is named for the operation it performs
and takes that endpoint's own arguments, so the name says what the call does.
The generation decision and its exceptions are recorded in
[ADR 0001](architecture/0001-openapi-spec-generated-tools.md).

## Core concepts

- **Profile**: A named NextDNS configuration that owns settings, lists, logs,
  analytics, and rewrites. Profile-scoped tools take `profile_id` and fall back to
  `NEXTDNS_DEFAULT_PROFILE` uniformly when it is omitted or blank.
- **Access control**: The server reads `NEXTDNS_READABLE_PROFILES` and
  `NEXTDNS_WRITABLE_PROFILES`. Reads/writes outside those profiles are rejected.
- **Read-only mode**: If `NEXTDNS_READ_ONLY=true`, write operations are blocked.
- **Request size ceiling**: A generated tool call whose serialized JSON request
  body exceeds `NEXTDNS_REQUEST_MAX_BYTES` (default 33,554,432 bytes / 32 MiB)
  is refused with an `invalid_argument` error naming the measured size and the
  cap before schema validation walks the body and before the request reaches
  the API. Raise the variable if you legitimately replace a larger collection.
- **Discovery**: By default (`NEXTDNS_TOOL_SEARCH=bm25`), `tools/list` exposes
  `overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool`; `search_tools`
  finds the other operations and every tool stays callable by exact name. A zero-hit
  search returns compact guidance under 2 KiB — domain areas and example query terms —
  never a catalog dump. Set `NEXTDNS_TOOL_SEARCH=off` to list the full catalog instead.
  Disclosure rules are in [ADR 0003](architecture/0003-bm25-progressive-tool-disclosure.md).

## Finding the tools

Each tool's description is the document's own description of the operation,
and its schema is that endpoint's parameters flattened into one level:
`profile_id` plus the path, query and body fields. Endpoints whose body is a
JSON array (full list replacement) take the array as one `body` argument the
document describes; endpoints whose body is an object have its properties
flattened in beside the path parameters.

Use `tools/list` — or `search_tools` under progressive disclosure — for the
authoritative catalog; this page describes the families, not all 81 names.

## Tool families

### Profiles
`listProfiles`, `createProfile`, `getProfile`, `updateProfile`, `deleteProfile`.
Use `listProfiles` first to discover the `profile_id` you need for other tools
(it paginates: pass the returned `cursor` back as `cursor` for the next page).

### Settings
Each settings category is its own endpoint pair: `getSettings` /
`updateSettings` (core options, e.g. web3 blocking), `getPrivacySettings` /
`updatePrivacySettings`, `getSecuritySettings` / `updateSecuritySettings`,
`getParentalControlSettings` / `updateParentalControlSettings`,
`getPerformanceSettings` / `updatePerformanceSettings`, `getLogsSettings` /
`updateLogsSettings`, `getBlockPageSettings` / `updateBlockPageSettings`.
Read a category first to see its current shape, then send only the fields you
want to change.

### Content lists
Per-domain allow/deny lists (`getAllowlist` / `addToAllowlist` /
`updateAllowlistEntry` / `removeFromAllowlist`, same shape for the denylist),
privacy blocklists and natives (`getPrivacyBlocklists`,
`addPrivacyBlocklist`, `removePrivacyBlocklist`, …), security TLDs
(`getSecurityTLDs`, `addSecurityTLD`, `removeSecurityTLD`), and parental
control categories and services (`getParentalControlCategories`,
`addToParentalControlCategories`, `updateParentalControlCategoryEntry`, …).
Full replacement is its own tool per collection (`replaceDenylist`,
`replacePrivacyBlocklists`, …) taking `body=[{"id": "value"}, ...]`.
Entry updates toggle `active` and address the entry by its id: parental
control spells the path parameter `id`, the other collections `entry_id`.

### DNS rewrites
`listRewrites`, `addRewrite`, `deleteRewrite`. `deleteRewrite` takes the
opaque rewrite `entry_id` from `listRewrites`, not the hostname.

### Logs
`getLogs` — recent entries (`raw=true` for unfiltered logs); `clearLogs` —
delete stored logs; `downloadLogs` — CSV export streamed to a local file, the
payload answers with the `file_path` and a bounded preview. The path is
temporary: each server retains only the newest 8 downloads, evicting the
oldest, and deletes its remaining downloads at shutdown. Time values can be
Unix timestamps or relative strings such as `-1d`.

### Analytics
One aggregate tool per metric — `getAnalyticsStatus`, `getAnalyticsDomains`,
`getAnalyticsQueryTypes`, `getAnalyticsReasons`, `getAnalyticsIPs`,
`getAnalyticsDNSSEC`, `getAnalyticsEncryption`, `getAnalyticsIPVersions`,
`getAnalyticsProtocols`, `getAnalyticsDevices`, `getAnalyticsDestinations` —
and a `…Series` twin for time-series data (everything except `domains`).
`getAnalyticsDestinations` requires `type`, one of `countries` or `gafam`.

#### Time window
`from` and `to` accept epoch seconds as a number, or a string: ISO 8601
(`2026-10-30T00:00:00Z`), a bare date (`2026-10-30`), `now`, or a relative
offset from now (`-1d`, `-12h`, `-30d`). `from` is optional on the aggregate
and logs endpoints: a request that names none covers the last day (`-1d`).
The `…Series` endpoints require `from` — upstream refuses a series request
that names none — so for the last day write `-1d`.
`to` omitted ends at now. The Grafana spelling `now-1d` is
not accepted upstream; write `-1d`.
`interval` (the `…Series` and `plotAnalytics` window size) is bounded to
60–86400 seconds, and `partials` accepts `none` or `all` (a boolean spelling
works too: `false` means `none`, `true` means `all`). The 2000-point
budget described under `plotAnalytics` guards the generated `…Series` tools as
well: a range that would return more points than that is refused with
`invalid_argument` rather than answered with a truncated series.

### plotAnalytics
Generate an interactive chart for supported metrics. Use a profile with query
history. Returns an interactive Prefab UI chart or an error if no data is available.

A series is limited server-side to 2000 points (the requested range divided by
`interval`) with `interval` between 60 and 86400 seconds. A request past either
limit is rejected with an `invalid_argument` error rather than silently
adjusted. The tool publishes no `limit`: the series endpoints consume none, so
the range and interval bounds above are the only exposure knobs.

The rendered chart is bounded independently of the fetch: it draws at most 250
downsampled intervals and at most 25 series - the busiest ones, with every omitted
series summed interval by interval into one `Other` series, so plotted totals still
match the summary. A rendered chart over the 256 KiB result ceiling is refused with
a `response_too_large` payload naming its size rather than delivered trimmed. The
stacked/unstacked toggle is client-side `Rx` state, so switching it costs no server
call and no LLM turn.

### overviewDashboard
Renders an interactive Prefab UI overview dashboard or individual widget card.
Use `section` to select what to display:
- `section="overview"` (default): Full overview layout mirroring the official NextDNS web interface (KPI cards, queries evolution chart, resolved & blocked domains).
- `section="all"`: Complete dashboard with all analytics cards appended.
- `section="kpi"`: Top 3 KPI metric summary cards.
- `section="domains"`: Top resolved domains card.
- `section="blocked_domains"`: Top blocked domains card.
- `section="reasons"`: Block reasons breakdown.
- `section="devices"`: Active client devices and models breakdown.
- `section="ips"`: Client IP addresses and ISP/geo details.
- `section="root_domains"`: Top aggregate root domains.
- `section="countries"`: Traffic breakdown by country destination/origin.
- `section="gafam"`: Google, Apple, Facebook, Amazon, Microsoft traffic share.
- `section="security"`: Encrypted DNS and DNSSEC validation rates.

Supports `view_type="auto" | "table" | "bar" | "pie"` and `domain_view="table" | "bar" | "pie"`.
`view_type` sets the format for cards that support it: domains, `reasons`, devices,
`countries` and `gafam` honor explicit `"table"`, `"bar"` and `"pie"` values. With
`view_type="auto"`, each card keeps its own default (a table for domains, devices and
countries, a bar chart for `reasons`, and a donut chart plus its table for `gafam`).
`section="ips"` is fixed-format: it always renders a table and ignores `view_type`
(it still forwards `limit`), as do the fixed metric cards in `section="kpi"` and
`section="security"`, which also ignore `limit` (`limit` is validated but never
applied by those two sections). `domain_view`
formats only the domain cards in `section="overview"` and `section="all"`, and an
explicit `view_type` overrides it there; the other cards appended by `section="all"`
follow `view_type` and keep their defaults when it is `"auto"`.

Rendering is bounded separately from `limit`: each table shows at most 100 rows and
paginates beyond 25 per page, a bar or pie chart draws its 24 busiest entries plus
one `Other` rollup (25 entries in all, with totals preserved), and the time-series
card draws at most 25 series including that rollup. A rendered page over the 256 KiB
result ceiling is refused with a `response_too_large` payload naming its size; ask
for fewer rows or one section at a time.

The dashboard also carries a client-side `Rx` explorer: the Table/Bar/Pie `viewMode`
selector switches views with zero server calls. Its Refresh and Lookup Domain buttons
call the read-only `visibility=["app"]` callbacks `refreshDashboardSection` and
`domainLookup`, which return bounded rows plus a summary and stay ACL-enforced like
every plain tool; `visibility=["app"]` is audience metadata, not authorization. The
raw wire listing includes these callbacks with `_meta.ui.visibility` for MCP Apps
hosts to filter, and `search_tools` excludes them.

### Generative UI (Beta)
Generative UI is an opt-in beta feature (disabled by default). When enabled by setting
`NEXTDNS_GENERATIVE_UI=on` (or `true`, `1`, `yes`), the server mounts its Prefab Generative UI provider
(`search_prefab_components`, plus `generate_prefab_ui` unless `NEXTDNS_READ_ONLY=true` withholds the
code-execution tool), enabling host apps like OpenWebUI to
dynamically author and render ad-hoc Prefab UI layouts in Pyodide. Why the provider is opt-in and how
its sandbox is bounded is recorded in [ADR 0002](architecture/0002-generative-ui-opt-in-provider.md).

### dohLookup
`dohLookup(domain="example.com", profile_id="<profile id>", record_type="A")`

## Common workflows

### Block a domain
1. `addToDenylist(profile_id="<profile id>", id="bad.example.com")`

### Allow a domain
1. `addToAllowlist(profile_id="<profile id>", id="safe.example.com")`

### Block a parental control category
1. `addToParentalControlCategories(profile_id="<profile id>", id="gambling")`

### Toggle a parental-control service
1. `updateParentalControlServiceEntry(profile_id="<profile id>", id="tiktok", active=False)`

### View blocked query trends
1. `getAnalyticsStatusSeries(profile_id="<profile id>", from="-1d", interval=3600)`
2. `plotAnalytics(metric="status", profile_id="<profile id>", from_time="-1d")`

### Add a DNS rewrite
1. `addRewrite(profile_id="<profile id>", name="router.home", content="192.168.1.1")`

### Delete a DNS rewrite
1. `listRewrites(profile_id="<profile id>")` — find the entry's opaque `id`
2. `deleteRewrite(profile_id="<profile id>", entry_id="<id-from-list>")`
