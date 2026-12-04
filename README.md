# Fonbet MCP

MCP server for reading Fonbet sports events and odds.

Important: Fonbet does not provide a stable public API contract for this use case. Use this server only where it complies with local law, the bookmaker rules, and request limits. Betting forecasts are not financial guarantees: the server helps analyze odds, probability, and value, but it cannot promise profit.

## Local install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
Copy-Item .env.example .env
```

## Local ChatGPT run

```powershell
$env:MCP_TRANSPORT="streamable-http"
$env:MCP_HOST="127.0.0.1"
$env:MCP_PORT="8000"
python -m fonbet_mcp.server
```

Local endpoint:

```text
http://127.0.0.1:8000/mcp
```

## Render Free deploy

This repo includes `render.yaml`.

1. Push this folder to a GitHub repository.
2. Open Render: https://render.com
3. New + -> Blueprint.
4. Connect the GitHub repository.
5. Render will read `render.yaml` and create `fonbet-odds-mcp`.
6. After deploy, use this ChatGPT connector URL:

```text
https://YOUR-RENDER-SERVICE.onrender.com/mcp
```

If you create a Web Service manually instead of Blueprint:

- Build command: `pip install -e .`
- Start command: `python -m fonbet_mcp.server`
- Environment variables:
  - `MCP_TRANSPORT=streamable-http`
  - `MCP_HOST=0.0.0.0`
  - `MCP_PATH=/mcp`
  - `MCP_MESSAGE_PATH=/messages/`
  - `MCP_DNS_REBINDING_PROTECTION=false`
  - `FONBET_BASE_URL=https://line-lb51.bk6bba-resources.com`
  - `FONBET_CURRENT_LINE_PATH=/events/listBase`
  - `FONBET_EVENT_VIEW_PATH=/events/event`
  - `FONBET_SCOPE_MARKET=1600`
  - `FONBET_TIMEOUT=20`

## MCP tools

- `fonbet_search_events` - search events by team, league, or sport.
- `fonbet_event_odds` - compatibility tool: first large page of event odds by `event_id`.
- `get_event_odds` - paginated full event markets; use `offset`, `limit`, `query`, and `next_offset`.
- `get_match_markets` - paginated match and linked sub-event markets, including unlabeled factors.
- `get_match_line` - compact, identified football markets for a match.
- `get_unlabeled_pairs` - inspect unlabeled factor pairs for manual verification.
- `fonbet_find_candidates` - find identified prematch football selections by start time, odds, and market category.
- `get_special_bets` - search current line for special/player/stat-style markets.
- `get_same_game_parlay` - inspect one event for same-game parlay ideas.
- `get_cross_match_specials` - inspect special-style markets across multiple events.
- `fonbet_value_check` - simple value-bet check from your estimated probability.

## Find prematch football candidates

Call `fonbet_find_candidates` with these MCP tool arguments:

```json
{
  "hours_ahead": 4,
  "min_odds": 1.40,
  "max_odds": 1.60,
  "markets": ["goals", "individual_totals", "double_chance"],
  "limit": 20,
  "offset": 0,
  "lang": "ru"
}
```

An empty argument object uses a four-hour window, the inclusive odds range 1.40–1.60,
all identified categories, a page of 50, and Russian. The window starts at the
time of the call. `hours_ahead` accepts values greater than zero and up to 12 hours.
`limit` accepts 1–500 and `offset` starts at zero.
The tool sorts by kickoff, event ID, market event ID, factor ID and threshold.
Each search returns an opaque `search_id`, its absolute `window_start` and
`window_end`, frozen `filters`, the coverage counters, and a `revision`.
Follow `next_cursor` to read the same revision without a new scan:

```json
{"cursor": "<next_cursor>", "limit": 20}
```

Legacy `offset` and `next_offset` are still accepted. With `search_id`,
an offset addresses the latest revision. Without an ID, an offset applies
to the currently resolved search for those filters. Use the cursor to pin a
revision across calls. Search filters and the absolute time window come from
the stored search when an ID or cursor is supplied. Pagination parameters do
not affect coalescing of identical searches.

When the scan reaches its deadline, `search_status` is `paused` and
`remaining_matches` counts fixtures still awaiting a terminal check. Resume the
same window with:

```json
{"search_id": "<search_id>", "resume": true, "limit": 20}
```

Continuation publishes a new sorted revision and checks only pending matches.
Existing cursors keep their earlier order and coverage counters. The server
rechecks pending fixtures against a current line and reports fixtures that have
left the window or become unavailable in `matches_no_longer_eligible`.
The initial line's identified price hints determine scan priority; matches
without hints remain in the queue. Terminal upstream errors are reported with
the original coverage. Start a new search to retry those fixtures.

Market filters match any listed value. Use `totals`, `individual_totals`,
`outcomes`, `handicaps`, `double_chance`, or `both_teams_score` for market
types. Use `goals`, `corners`, `yellow_cards`, `fouls`, `shots_on_target`,
`offsides`, `throw_ins`, `goal_kicks`, `shots`, or `woodwork` for the
underlying statistic. `halves` includes identified first- and second-half
markets. `statistics` includes the additional statistics from fouls through
woodwork. Each candidate has a `category`, `statistic`, `period`, `side`,
and match, market event and factor IDs. Russian metadata drives recognition.
For other languages the tool requests localized team and league names and uses
the Russian names where the feed has no translation. Market labels remain Russian.

Quote `received_at` and `line_received_at` are UTC receipt timestamps from
this server. Odds come from the event detail response. The effective age
includes the upstream HTTP `Age` header when present. Page reads preserve
`received_at`. A quote marked `snapshot` is eligible for display under the
current freshness limits. During replay, both source cache TTLs must still be
valid. Stale or superseded quotes and quotes past their recorded kickoff retain
their position and have `odds: null`.

To verify only the current page, pass `refresh: true` with a cursor or
`search_id`. An unchanged and available quote gets `quote_status: "verified"`
and a separate `verified_at`. A changed, blocked, missing or unverifiable
quote keeps its position, gets an explicit status, and has `odds: null`.
A timeout or upstream error can leave a partial page, with `partial: true`
and structured `errors`. A failed line request returns `status: "error"`.
An empty valid line returns `status: "ok"`. `search_status` reports scan
coverage separately from the current page's quote availability.
`root_events` counts distinct root events in the line. `eligible_matches` counts
prematch football fixtures in the requested window. `matches_checked` counts
admitted detail checks, including checks that fail or run out of time.
`matches_completed` counts fixtures with fresh, processed details, including
usable parts of incomplete responses. `skipped_events` is the difference
between `root_events` and `matches_completed`. `markets_processed` counts all
factor rows examined in eligible detail blocks, including invalid rows
(`invalid_market_rows`) and duplicates. `total_candidates` counts selections
before pagination. Identified aliases at equal prices count once. Conflicting
prices for the same selection suppress that selection before applying the odds
filter and increment `conflicting_markets`.

At capacity, the tool reports `search_capacity` for a refused scan,
`request_capacity` when a detail check cannot be queued, and explicit
`match_capacity` or `result_capacity` when a search exceeds its storage limits.
The application keeps up to four revisions per search. Expired or evicted
searches and revisions return `search_expired` or `revision_expired`.

`diagnostics` reports lookup hits and misses, coalesced detail and search
requests, actual HTTP attempts and retries, queue wait, network and processing
seconds, and quote age. The queue and network durations sum time across
workers. An HTTP attempt shared by multiple calls is attributed to its
originating operation. `scan_diagnostics` preserves the counters at the point
a revision was published. Results are in memory and expire on process restart.

`threshold_is_integer` distinguishes whole from fractional parameters.
Settlement details such as refunds, quarter-line splits, and extra time require
confirmation in the Fonbet betslip. This tool screens prices and makes no
probability or return forecast.

### HTTP client settings

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `FONBET_NETWORK_DIAGNOSTICS` | false | Enable JSON network and wait diagnostics |
| `FONBET_NETWORK_PROBE_ENABLED` | false | Register the on-demand, fixed-target DNS/TCP/TLS probe |
| `FONBET_LINE_TTL` | 10 | Cache TTL for the general line, in seconds |
| `FONBET_EVENT_TTL` | 15 | Cache TTL for event details, in seconds |
| `FONBET_LINE_CACHE_SIZE` | 8 | Maximum cached line responses |
| `FONBET_EVENT_CACHE_SIZE` | 256 | Maximum cached event responses |
| `FONBET_REQUESTS_PER_SECOND` | 5 | Maximum outbound request start rate per server process |
| `FONBET_MAX_CONCURRENCY` | 4 | Maximum concurrent upstream requests per server process |
| `FONBET_MAX_INFLIGHT_REQUESTS` | 32 | Maximum distinct upstream requests active, queued, or waiting to retry per server process |
| `FONBET_MAX_CONCURRENT_SEARCHES` | 2 | Maximum simultaneous candidate scans or page verifications per server process |
| `FONBET_SEARCH_CACHE_SIZE` | 8 | Maximum retained searches per server process |
| `FONBET_SEARCH_STATE_TTL` | 180 | Absolute retention of search metadata and cursors, in seconds |
| `FONBET_SEARCH_MAX_CANDIDATES` | 10000 | Maximum stored selections per search |
| `FONBET_SEARCH_MAX_MATCHES` | 3000 | Maximum frozen fixtures per search |
| `FONBET_RETRIES` | 2 | Additional attempts on network errors, timeouts, HTTP 429, and HTTP 500/502/503/504 |
| `FONBET_MAX_RETRY_DELAY` | 5 | Maximum retry wait, in seconds |
| `FONBET_MAX_SNAPSHOT_AGE` | 60 | Maximum snapshot age and scan deadline, measured from receipt of the line |

Set the line or event TTL or cache size to zero to disable reuse for that source.
Search metadata retention is independent of quote freshness. Concurrent
identical requests share one upstream operation. All MCP sessions served by the
same process share the client, caches and rate limits. A longer upstream
`Retry-After` pauses new upstream requests and returns a visible error to the
caller. Expired cache entries are never used as a fallback.

### Reading the network diagnostics

Set `FONBET_NETWORK_DIAGNOSTICS=true` on a test deployment to write one compact
JSON record per completed HTTP attempt and one summary per unique line or event
fetch. The client attaches the documented HTTPX/httpcore trace extension to the
existing request. It sends no diagnostic traffic. The CLI writes JSON lines to
stderr. The records omit URLs, arguments, event IDs, headers, raw exception
messages and response bodies.

| Record | Timing and attribution |
| --- | --- |
| `fonbet_http_attempt` | `operation_id`, `tool_id` of the originating call, `kind`, 1-based attempt, UTC start and end, elapsed milliseconds, status if received, and an allowlisted error type, code and description |
| `fonbet_http_operation` | Total elapsed time and attempts of the unique fetch, including semaphore wait, rate limiter, actual backoff, HTTPX and JSON decoding |
| `fonbet_http_join` | Time a second caller awaited an already active fetch, attributed to that caller with the same `operation_id`. Cancellation of one waiter can precede completion of the shared request |
| `fonbet_tool_complete` | Whole MCP tool wall time, including local work. `completed` means the tool returned a result, which may describe a partial search or error |
| `fonbet_tool_processing` | Local result processing in `fonbet_search_events`. For candidate scans, use the existing `processing_seconds` in the tool's diagnostics |

`slot_wait_ms` is the application's semaphore wait. `rate_wait_ms` includes the
global rate lock and spacing or cooldown while the slot is held. `duration_ms`
on attempts covers the HTTPX call, including any internal pool wait and body
read. The operation's `http_ms` is the sum of those attempt durations.
`backoff_ms` is the scheduled delay and `backoff_elapsed_ms` is the measured
sleep, including scheduler delay. An HTTP error can report a parsed
`retry_after_ms` even when it exceeds the allowed wait. Parallel attempt totals
are not comparable to the wall time of a whole multi-match search.

The `phase_ms` map records only phases observed by httpcore. With HTTPX 0.28.1
and httpcore 1.0.9, `connect_tcp` includes any resolver work as well as connection
establishment. TLS handshake, response headers, and body read have separate
trace spans. The trace has no separate DNS or HTTP pool timer. DNS and TLS errors
are classified only when a typed exception is available from HTTPX or the
trace. `failed_phase` gives the observed failing stage when available.
`PoolTimeout` is identifiable without a pool wait duration. A missing connect
or TLS phase can occur on a reused connection. `trace_observed: false` means
the transport reported none of the recognized spans. Trace names may vary with
httpcore versions. [HTTPX trace extension](https://www.python-httpx.org/advanced/extensions/#trace)

Example excerpts with selected fields and illustrative timings:

```jsonl
{"event":"fonbet_http_attempt","operation_id":"op-success","kind":"line","attempt":1,"duration_ms":392,"http_status":200,"phase_ms":{"connect_tcp":41,"tls_handshake":68,"response_headers":210,"response_body":71},"retry_reason":null}
{"event":"fonbet_http_attempt","operation_id":"op-retry","kind":"line","attempt":1,"duration_ms":20001,"http_status":null,"exception_type":"ConnectTimeout","failed_phase":"connect_tcp","retry_reason":"connect_timeout","backoff_ms":250}
{"event":"fonbet_http_attempt","operation_id":"op-retry","kind":"line","attempt":2,"duration_ms":20002,"http_status":null,"exception_type":"ReadTimeout","failed_phase":"response_headers","retry_reason":"read_timeout","backoff_ms":500}
{"event":"fonbet_http_attempt","operation_id":"op-retry","kind":"line","attempt":3,"duration_ms":740,"http_status":200,"retry_reason":null}
{"event":"fonbet_http_operation","operation_id":"op-retry","kind":"line","attempts":3,"elapsed_ms":41505,"http_ms":40743,"backoff_elapsed_ms":752,"outcome":"success"}
```

On a test Render service after review, group records by `operation_id` and
compare a slow fetch to a successful fetch of the same kind. Check attempt
counts and failures first, then compare semaphore and rate waits, the connect
and TLS spans, the response-header wait and body read. A `fonbet_http_join`
record is a caller waiting for the original operation and should not be counted
as a network attempt. When the evidence is collected, turn the flag off to
restore the usual log volume.

### On-demand DNS, TCP and TLS probe

`fonbet_network_probe` takes no arguments and is registered only with
`FONBET_NETWORK_PROBE_ENABLED=true`. The two fixed targets are
`line-lb51.bk6bba-resources.com:443` and `www.cloudflare.com:443`. Cloudflare
serves as an independent public HTTPS reference with geographically distributed
edge servers. Its reachability provides a comparison for outbound DNS and TCP/TLS
from the same process to a separate destination that can use a different network
route. The probe sends no HTTP request or application data.

The probe uses the system resolver with an explicit timeout. It reports distinct
IPv4 and IPv6 addresses with their original resolver positions, whether each
address is eligible, and whether each family was present. A missing family in a
successful DNS answer does not establish that Render lacks that network family.
At most 32 resolver entries are reported per target. An absent family is marked
`unknown` when the result was truncated or resolution failed. The probe
connects to at most the first two public addresses per family for Fonbet and to one
public control address, preferring IPv4 for the latter. It rejects private,
loopback, link-local, multicast, scoped and other special-purpose addresses.

The TCP checks use the validated numeric addresses on port 443. TLS starts only
on a connected socket, with the original hostname as SNI and the standard CA
and hostname checks. Each DNS, TCP and TLS stage has a 3-second timeout, with
a 12-second deadline for the call and bounded socket cleanup. Connections
are closed after the handshake. One probe can run at a time and accepted calls
are spaced by at least 60 seconds per process. If the OS resolver is still
running after an asyncio timeout, subsequent attempts return `resolver_busy`
until it settles. Python cannot interrupt the native resolver call. Timings
use the process monotonic clock and include scheduling in the observed stage.
No probe routing or socket is reused for the Fonbet line.

Response fields include `status`, `duration_ms`, `deadline_ms` and `targets`,
each with a role, host, port, ordered DNS results and per-address measurements.
`complete` means the diagnostic finished and can contain failed stages.
`deadline` preserves the partial results. Rejected calls return `busy`,
`resolver_busy` or `rate_limited`. A successful phase reports `status: "ok"`
and its duration. Failed phases carry a fixed `error_type` and `error_code`,
plus numeric `errno` when available. `not_run` indicates that a prerequisite
failed. Example excerpts using synthetic timings and addresses:

```jsonl
{"status":"complete","targets":[{"role":"fonbet","dns":{"status":"ok","duration_ms":6,"addresses":[{"order":1,"family":"IPv4","ip":"93.184.215.14","eligible":true}]},"connections":[{"ip":"93.184.215.14","tcp":{"status":"ok","duration_ms":42},"tls":{"status":"ok","duration_ms":70}}]}]}
{"status":"complete","targets":[{"role":"fonbet","dns":{"status":"timeout","duration_ms":3001,"error_type":"TimeoutError","error_code":"timeout","errno":null,"addresses":[]},"connections":[]}]}
{"status":"complete","targets":[{"role":"fonbet","dns":{"status":"ok","duration_ms":8},"connections":[{"ip":"93.184.215.14","tcp":{"status":"error","duration_ms":15,"error_type":"ConnectionRefusedError","error_code":"connection_refused","errno":111},"tls":{"status":"not_run"}}]}]}
```

The previous Render measurements showed six timeouts in `connect_tcp` before
TLS, with negligible application queuing. This phase combines resolution and
TCP, so the existing trace cannot establish which one timed out. If DNS
succeeds and only Fonbet addresses fail TCP while the control succeeds, the
failure is narrower than a general outbound failure. A single region and one
control route cannot establish where traffic is dropped, whether a regional
restriction applies or who imposed it. Comparing address families only works
when the resolver returns a public address for each family.

After review, use the diagnostic branch on **fonbet-mcp-test** only. Set
`FONBET_NETWORK_PROBE_ENABLED=true` to expose the new tool and keep
`FONBET_NETWORK_DIAGNOSTICS=true` to compare it to existing attempt logs.
Refresh the tool list in the test connection, confirm 12 tools and call
`fonbet_network_probe` with `{}`. Compare the two target results and the
per-family TCP results. If a repeat is needed, observe the 60-second cooldown.
Use the normal line tool separately to correlate the stage with the original
latency. Disable the probe flag after collecting evidence.

The probe uses the Python standard library. The earlier HTTPX trace was checked
with HTTPX **0.28.1** and **0.29.0**, both using httpcore **1.0.9**. The same
loopback tests observed TCP, TLS and both response spans under both versions.
This validates the hooks used here, while real Render timings can depend on the
runtime and network. The current install uses `pip install -e .` and version
ranges, so future clean builds can resolve different direct and transitive
dependencies. For a reproducible diagnostic deployment after approval, lock the
tested Python and build tools plus the full dependency graph, including both
HTTPX and httpcore, and verify that lock in CI. Keep trace compatibility tests
on the two versions while both are supported.

Run the full suite with `python -m unittest discover -s tests -v`.

## Extended football line (opt-in branch)

After deploying this branch, the existing `get_match_line("Сантос - Гремио")`
tool preserves `market_sections` (verified full-time goal, corner and yellow-card
totals) and adds `expanded_market_sections`, grouped by statistic and period.

Additional explicitly named statistics: fouls, shots on target, offsides,
throw-ins, goal kicks, all shots, and shots hitting the woodwork. It also lists
known factor-ID result, double-chance and handicap selections, plus
first-/second-half totals when the corresponding sub-event exists.

**Safety/accuracy:** The new output includes only known factor IDs in matching
root/child/grandchild football sub-events. It does not infer unknown factors
from price, factor adjacency, or numerical parameter. Period markets are kept
separate and returned odds are not win-probability forecasts. The
`identification_basis` flag means an identified mapping, not fresh validation
against the Fonbet user interface. Before placing a bet, confirm the
selection and settlement rules in the Fonbet betslip.

`expanded_market_count` and `selected_market_count` reflect extra identified
selections. `get_match_markets` remains available for all unrecognized factors.
No account, login, or bet-placement functionality is added.
OAuth and deployment configuration remain unchanged.

Tests: `python -m unittest discover -s tests -p 'test_expanded_summary.py'`.

## Current Fonbet endpoints

- `GET /events/listBase?scopeMarket=1600&lang=ru`
- `GET /events/event?eventId=...&scopeMarket=1600&lang=ru`

Odds are read from `customFactors[].factors[]`; `f` is the factor id and `v` is the decimal odds value.


## Security / optional OAuth 2.1

**Until enabled, this public Render MCP endpoint remains unauthenticated.**
It reads public Fonbet odds and has no account-login or betting tools, but
other people can invoke the tools and consume Render capacity.

ChatGPT custom MCP plugins support OAuth or no authentication, not custom
API-key request headers. A secret in a public URL is not a reliable substitute.

### Setup (only after an OAuth provider is ready)

1. Configure an OAuth/OIDC authorization server supporting authorization-code
   flow with PKCE S256, ChatGPT-compatible CIMD/DCR client onboarding, and
   discoverable issuer metadata. Configure its allowed users and token audience.
2. Configure access tokens as RS256/ES256 signed JWTs with JWKS, and claims
   `iss`, `aud`, `sub`, `exp`, plus scope `fonbet:read` (in `scope` or `scp`).
   Support refresh tokens / `offline_access` for stable ChatGPT connections.
3. In the **Render dashboard > your service > Environment**, set:

   - `MCP_AUTH_MODE=oauth`
   - `MCP_OAUTH_ISSUER=https://EXACT-OAUTH-ISSUER`
   - `MCP_OAUTH_JWKS_URL=https://PROVIDER-JWKS-ENDPOINT`
   - `MCP_OAUTH_RESOURCE_URL=https://SERVICE.onrender.com/mcp`
   - `MCP_OAUTH_AUDIENCE=https://SERVICE.onrender.com/mcp` (or provider's API audience)
   - `MCP_OAUTH_REQUIRED_SCOPES=fonbet:read`

   Do not put secret credentials in GitHub or `render.yaml`. The provider
   must issue tokens with the same audience and scopes as the server expects.
4. Switch your **ChatGPT > Plugins > Fonbet Odds** authentication setting
   to OAuth / reconnect with OAuth; complete provider login and consent.

**Safe rollout:** Leave `MCP_AUTH_MODE=none` (or unset) until the provider
and ChatGPT login are ready; otherwise the existing plugin will stop working.
For zero disruption, test using a separate protected Render service first.
A rollback to `none` restores old access **but makes the endpoint public again**.

Invalid OAuth configuration fails on startup instead of silently falling back
to no authentication. Valid mode checks JWT signatures, issuer, audience,
expiration and scopes. This server verifies tokens but does not issue them.
