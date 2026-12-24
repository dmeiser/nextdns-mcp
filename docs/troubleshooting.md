# Troubleshooting

Fix common setup and runtime issues.

## Extra/Unknown Fields in Tool Input

**Problem:** AI clients (like OpenAI) or CLI tools may send extra/unknown fields with tool arguments that don't match the tool's input schema, causing validation errors like "Unexpected keyword argument".

**Solution:** Every tool normalizes arguments in-tool with `normalize_arguments` (`src/nextdns_mcp/spec/normalize.py`) before running its compiled `pydantic_core` validator. This guarantees:

- **Extra top-level fields are dropped and reported** (no error): the result carries `ignored_arguments` naming every field that was not applied, plus a `hint` naming which tool or surface accepts that field. Nothing is dropped silently
- **Type safety is maintained** for known fields through strict validation after top-level string-scalar coercion (`"true"`, `"86400"`); nested body fields are never coerced or stripped
- **Behavior is identical** across generated, composite, and disclosure-proxied calls because normalization runs inside the tool boundary rather than middleware

The middleware inspects each tool's parameter schema and removes any arguments that aren't defined in the schema. For example:

```python
# Tool expects: {"domain": str, "record_type": str}
# Client sends: {"domain": "example.com", "record_type": "A", "extra": "ignored", "schema_hint": "..."}
# The call runs as: {"domain": "example.com", "record_type": "A"}
# And the answer says what was not applied:
#   {"ignored_arguments": ["extra", "schema_hint"], "hint": "these arguments are not parameters of this tool and were not applied …"}
```

See [ADR 0001](architecture/0001-openapi-spec-generated-tools.md) and [ADR 0010](architecture/0010-fail-closed-transport-and-typed-errors.md) for the normalization and typed-error contracts.
Normalization removes unknown top-level tool arguments; nested body objects are validated strictly against their schema without dropping fields.

## "NEXTDNS_API_KEY is required" or 401 errors
- Set `NEXTDNS_API_KEY` in your environment.
- Alternatively set `NEXTDNS_API_KEY_FILE` to a readable file containing only the key.

## 403: Read/Write access denied
- Check `NEXTDNS_READ_ONLY` (true disables all writes).
- Verify `NEXTDNS_READABLE_PROFILES`/`NEXTDNS_WRITABLE_PROFILES` (unset denies all; use `ALL` to allow all).
- Check `NEXTDNS_PROTECTED_PROFILES`: a listed profile is unwritable even under `NEXTDNS_WRITABLE_PROFILES=ALL`, and that denial is the feature working, not a misconfiguration (see [safety.md](safety.md)).
- Ensure the `profile_id` you call is permitted.
- If the message is `Forbidden URL: <url>`, the access-control layer could not classify the request URL against a profile you may reach — normally an id in the URL that is not a valid profile id (6 to 10 lowercase alphanumeric characters; `listProfiles()` returns the valid ones).
- If the message is `Blocked request to non-NextDNS host: <host>`, the request targeted a host outside the client's destination allow-list and was refused before any request was sent. See [safety.md](safety.md).

## Only four tools are listed
That is the default, not a broken server. `NEXTDNS_TOOL_SEARCH` defaults to `bm25`, so `tools/list` advertises `overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool`. Call `search_tools` with what you want to do to get exact names and input schemas, or pass a known exact tool name directly to `call_tool`. Every tool remains callable — disclosure filters the listing, never access. Set `NEXTDNS_TOOL_SEARCH=off` to list the full catalog instead (see [configuration.md](configuration.md)).

## Log download refused
- If `downloadLogs` returns `Refusing log download redirect to a non-public or non-https destination`, the download endpoint pointed its redirect at a destination that is not https on a globally routable host, and the redirect was refused before that target was contacted. See [safety.md](safety.md).

## Invalid JSON or array expected
- Bulk tools take a JSON array of entry objects, e.g. `'[{"id": "ads.example.com"}, {"id": "tracker.net"}]'`.
- Use single quotes to avoid escaping inner quotes in shells.
- Every generated call validates its arguments against that endpoint's published schema before any request goes
  out: `body` must be an array of objects with a string `id`, and a value that fails the schema is rejected there,
  without reaching the API. Upstream validates the body too, so a shape the schema lets through and NextDNS does
  not still comes back as a typed `http_error` carrying the upstream error document.

## Network/DNS issues
- Ensure outbound HTTPS to `api.nextdns.io` and `dns.nextdns.io`.
- Increase `NEXTDNS_HTTP_TIMEOUT` if needed, then restart the server process: the timeout is read when the HTTP clients are built, so an in-place change has no effect (see [configuration.md](configuration.md)).

## Missing or invalid profile
- Every tool with a `profile_id` parameter falls back to `NEXTDNS_DEFAULT_PROFILE` when `profile_id` is omitted or blank. Set `NEXTDNS_DEFAULT_PROFILE` in the environment, or pass `profile_id` explicitly on the call; an explicit value always wins.
- If neither supplies a profile ID, every tool returns the same typed error code `missing_required_argument` naming `profile_id` with a hint to call `listProfiles()`. Composites and generated tools never use different codes for the same omission.
- A malformed `profile_id` (wrong length or characters) or a path-unsafe value (`a/b`, `..`, `%`, or a `#` fragment) returns `invalid_profile_id` before the request path is built. Profile IDs are 6 to 10 lowercase alphanumeric characters; `listProfiles()` returns the IDs this API key can reach.
