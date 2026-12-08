# DEMO V2 — Backend API Contract Requirements

27 November2026: read-only `GET /demo/api/v1/research/status` also exposes
`control:{available,start_attempted,last_request_id,result}` for root-local warm
pilot activation. No HTTP start/stop route is exposed. Existing `live.active` and
durable snapshots, not control acceptance, prove recording. See MARKET_RECORDER.md.

Product-level contract; exact schemas may evolve. Frontend is separate.

Principles: authenticated JSON APIs, unambiguous timestamps, decimal-safe money/prices, pagination, documented filters, stable machine-readable errors, health/freshness semantics, no secrets.

Auth: privately provisioned DEMO credentials; no LIVE env/DB lookup. Separate DEMO session; logout/current-user. Optional additional accounts are configured through `DEMO_AUTH_USERS_JSON` (username to encoded password hash), alongside the existing primary account. All accounts share the DEMO workspace and permissions; usernames do not imply roles. Production accepts Argon2id only. Adding an account preserves existing primary sessions; additional sessions are bound to their configured account/hash. Logout retains its documented all-DEMO-sessions revocation semantics.

Rules API: list/get/create/edit-version/enable/disable/duplicate-or-copy/delete-archive. Include id, name, markets, exact trigger, share size, frequency, TP/SL, weekly schedule, internal windows, underlying conditions, status, timestamps, trade count, rule-wallet/accounting.

Trades API: list/filter OPEN+CLOSED by rule, asset, market, timeframe, side, status, date range and underlying movement dimensions. Trade detail should include rule/version snapshot, market instance, side, entry/exit timestamps/prices, gross shares, entry notional, buy fee, net shares, exit reason, sell fee, total fees, net proceeds/P&L, underlying open/entry/exit values, movements and provenance.

KPI API: same filter semantics as trade list. Return wallet/scoped net cash flow, success rate, positive, negative, total trades, total fees. Break-even excluded from success denominator.

Elapsed entry filter: both `GET /demo/api/v1/trades` and `/kpi` accept optional
integer `entry_elapsed_min_seconds` (0–3599, inclusive) and
`entry_elapsed_max_seconds` (1–3600, exclusive); start must precede end.
Compare the timezone-aware `entry_at` against each joined market's actual
`starts_at`, independently of rule entry windows, date filters and telemetry.
An omitted start means zero; an omitted end means that market's own `ends_at`.
When active, this predicate always excludes entries outside `[starts_at, ends_at)`.
It composes with all existing filters and uses the same bounded read path for
pages and KPI. The UI accepts minutes:seconds and adapts its limit to 5m/15m/1h;
with mixed markets, offsets are evaluated separately for each market, with its
own end. Changing to a shorter timeframe resets an out-of-range start to zero
and an out-of-range end to that market's end. Reset removes this filter.

Market/live-price API: catalog, active market instance/times, UP/DOWN bid/ask summary, freshness and useful listening state. Frontend must not discover token IDs itself.

Health API: READY/DEGRADED/NOT_READY, machine-readable reasons, component status, freshness, reconnect/recovery state.

Maintenance API: Reset Trading Data, Factory Reset Demo. Never touch LIVE.

Streaming: if WS/SSE is used, document contracts for live prices, health changes and trade changes. Polling is acceptable where simpler but live UX must stay timely.

Prefer generated OpenAPI where practical and keep contract updated for the external UI agent.

## Scoped readiness and pipeline diagnostics

`GET /health` stays public shallow liveness. `GET /ready` returns 503 only for
NOT_READY, and 200 with an explicit state for READY/DEGRADED. Authenticated
`GET /demo/api/v1/health` adds `entry_scope`, `global_blocker_codes`, `pipeline`
and `underlying` diagnostics. `entries_allowed=true` means global prerequisites
permit evaluation; each rule still needs its own fresh/stable market/research
inputs, schedule/window, current version and remaining quota. A stale local book
cannot grant entries, even when another market keeps the global state DEGRADED.

`pipeline.streams` contains per-timeframe queue depth/capacity/high-water,
published/delivered/rejected counts, invalidation reasons and monotonic age.
`pipeline.decision_metrics` contains per-shard owner observation/commit counts,
processing/commit time and explicitly fenced local observations. Worker failure
returns `503 DEMO_DECISION_WORKER_UNAVAILABLE` for commands with uncertain/no
acknowledgement; callers must reload durable state rather than blindly retry.
Rule version conflicts remain 409. Commands and financial actions share one owner.
Historical reads run outside the ASGI loop; health consumes cached metrics only.

Market-data health distinguishes READY_EMPTY (verified snapshot, null prices),
READY, STALE and AWAITING_SNAPSHOT, with exchange and receipt ages. Reference
health distinguishes source age from last successful HTTP fetch age; a newly
fetched old trade remains ineligible for filters requiring fresh data.
Notifications: authenticated `GET/PUT /demo/api/v1/notifications` exposes/saves
enabled state, up to 10 recipients, opt-in categories, Jerusalem daily time and
1/3/6-hour periodic reports. PUT requires CSRF and expected_revision.
`POST /demo/api/v1/notifications/test` queues an explicit rate-limited test to
saved recipients only when both preference and private server transport gates
are enabled. Status distinguishes SMTP acceptance, failure and uncertain results;
neither credentials nor message bodies are returned. See EMAIL_NOTIFICATIONS.md.

Resource notification additions: opt-in event codes `NETWORK_HIGH`, `CPU_HIGH`,
`RAM_HIGH`, `DISK_HIGH`; settings `network_mib_per_second` (0.01–100000, default 10),
`cpu_percent`, `ram_percent`, `disk_percent` (1–100, default 90), and
`resource_duration_seconds` (10–3600, default 60). Metrics use existing host
telemetry; alert once per incident, rearm after 120 seconds below 80% of threshold.

Trade list/detail responses include required `serial_number` (positive safe JSON
integer). It is a global durable label, never a page index or per-rule counter.
UUID `id` and `/trades/{position_id}` paths remain unchanged. Read endpoints never
allocate numbers. Backfill is performed transactionally before runtime workers
start; new allocation commits with position/ledger insertion. Metadata keys are
`trade_serial:<position UUID>` and `trade_serial_counter`, in the existing DEMO
metadata table. No schema migration or new dependency. Explicit trading/factory
reset deletes trade mappings and retains the counter to prevent number reuse.

Notification settings now support `recipient_events`, a mapping of lowercase
mailbox to an array of selected event codes, with at most 10 keys. Keys must
belong to the saved recipients; invalid/duplicate mailbox variants or event
codes are rejected. An explicit empty array opts that recipient out of automatic
alerts. A missing key inherits the legacy `events` array, preserving existing
settings without any migration or writes on GET. Enabled settings require at
least one effective recipient/event subscription; `events: []` is allowed when
an individual subscription is nonempty. Example:

```json
{
  "recipient_events": {
    "ops@example.com": ["SYSTEM_FAULT", "NETWORK_HIGH"],
    "reports@example.com": ["DAILY_SUMMARY", "PERIODIC_SUMMARY"]
  }
}
```

All collectors use the union of effective recipient choices to decide what to
observe, and both queue insertion and delivery check the individual recipient.
Changing preferences cancels pending old-preference messages as before. Shared
report times, periodic hours and resource thresholds retain their existing
semantics. The explicitly confirmed test action targets all saved recipients,
including recipients that opted out of automatic alerts.

## Manual filtered Excel email export

GET/POST `/demo/api/v1/trade-exports`: authenticated recipient/status listing and
explicit CSRF-protected submission. POST body contains `recipient`, `filters`
(exact TradeFilter, without pagination) and UUID-v4 `request_id`; HTTP 202 means
queued or previously accepted under the same idempotency key. One recipient from
the fixed user-requested list, one active background job globally, bounded XLSX
and independent of automatic notification opt-ins. Summary and all matching
trades share a read-only DB snapshot at worker start. SENT is SMTP acceptance;
UNKNOWN is terminal and never automatically resent. Full contract, limits,
permissions and UI semantics: `FILTERED_TRADE_EXPORT.md`.

`pipeline.research_recorder` adds cached `active`, `reason`, `metrics`, `quality`,
`queue_depth`, `bytes_used`, `warning` to authenticated health. OFF has no research
files, writer or subscription demand. Budget warnings are `70_PERCENT` and
`85_PERCENT`; fault/limit stop does not block trading health or auto-enable later.
No public recording-control or history API is added. Internal chronological
history and WAL-aware backup interfaces are documented in MARKET_RECORDER.md.


Resource telemetry adds optional cached `cgroup`: availability, memory current/
high/max, memory events and deltas, optional CPU/I/O/pressure counters, including
service children/cache. Unavailable cgroup is not a trading-readiness blocker;
it prevents research admission. Research health adds bounded per-family sampled
seconds and observed/provider reconnect/recovery counters. Durable quality is
available from the offline read-only pilot report; sampled counts are not proof
of successful writes. No new public control or unauthenticated pipeline API.

## Read-only market research — 22 November 2026

Authenticated `/demo/api/v1/research/{status,markets,snapshots,chart,quality,export.csv}`
contracts, limits and quality semantics are documented in `MARKET_RESEARCH_PAGE.md`.
They use the separate research DB only. Local implementation is not a statement
that research storage, deployment or a real pilot has been approved or completed.

Research email export: authenticated GET/CSRF POST `/research/mail-exports`,
shared with the existing single manual-export queue and its three recipients.
POST filters `{instance,start,end}` export all saved paired snapshots in one
instance and <=24h inclusive range. See `RESEARCH_MAIL_EXPORT.md` for safety,
limits, precise price units and SMTP acceptance semantics.

## Stop-loss delay opt-in

Rule create/update/view and entry rule snapshots include strict boolean
`stop_loss_delay_enabled`, default `false`. `true` requires non-null `stop_loss`;
invalid types or enabling without SL are rejected. The fixed delay is 30 seconds
from the persisted entry observation timestamp, per position. The entry version
remains authoritative after edits. Legacy snapshots omit the field and read as
false. No delayed forced close: a fresh bid must still meet the SL threshold at
or after the boundary. TP and official resolution do not wait.

26 November follow-up: delay is now user-selectable with strict integer
`stop_loss_delay_seconds` from 1 through 3600, default 30. The enabled toggle
remains false by default. The selected duration is immutable per entry version;
all boundary, freshness, concurrent-position and no-backfill semantics above
apply to the chosen duration. UI shows seconds beside the SL field.

## Public protocol compatibility — 8 December2026

Market instances expose protocol_version (v1/v2); it is persisted in existing
metadata_json and legacy records default to v1. Discovery/official resolution
select the protocol-specific IDs/status; unknown versions, malformed IDs and
identity mismatch have explicit health/incident codes. See PROTOCOL_V2_RELEASE.md.
Authenticated pipeline.activity exposes cached no-market and eligible-time-without-
entry timers and idle rule IDs. These diagnostic warnings never change entry
policy. entries_allowed retains its documented global-prerequisites semantics.
