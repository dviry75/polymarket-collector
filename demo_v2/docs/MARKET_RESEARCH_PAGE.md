# DEMO market research page — 22 November 2026

Status: implemented locally; not installed or enabled in the VM. The current user
explicitly authorized existing-frontend implementation, overriding the historical
frontend ownership restriction for this task only. No LIVE/decision/accounting
semantics, financial schema or SMTP changes are included. No GitHub publication.

## Reuse map

| Capability | Existing source | Choice | Reason |
| --- | --- | --- | --- |
| Best-level recorder / quality / disk fence | `research/recorder.py`, `research/storage.py` at f90ced3 | ADAPT | Keep the writer and guards; add committed counters and a research-only read index |
| Authentication / permissions | `api/dependencies.py:require_demo_session` | REUSE | Same DEMO cookie, session revocation and permissions on every research route |
| Resource telemetry | `resources.py`, runtime cached loop/stream state | REUSE | No new synchronous disk telemetry in HTTP/event-loop paths |
| Shell, navigation, API client | `frontend/src/app.js`, `api/client.js` | ADAPT | Hebrew RTL custom element in the actual workspace, no new application or dependencies |
| UI tests | existing Node/Playwright harness and temporary fake backend | REUSE | Same real browser login; no additional login bursts or weakened auth limits |
| Financial repository / decision owner | existing DEMO implementation | REFERENCE ONLY | Research SQL never opens or migrates its DB |
| LIVE execution, credentials, production SMTP | LIVE paths / private env | DO NOT USE | Outside scope; all tests and measurement use temporary state |

## Routes and data contracts

All routes require an existing DEMO session and use `/demo/api/v1/research`:

| GET path | Query | Result |
| --- | --- | --- |
| `/status` | none | Actual in-process state plus independently marked durable summary |
| `/markets` | asset BTC/ETH, timeframe 5m/15m/1h, start/end Unix UTC seconds, optional cursor/limit | Indexed catalog page with metadata, tokens, first/last stored seconds and count |
| `/snapshots` | instance, start/end, optional integer cursor/limit | Chronological paired raw seconds; decimal price/size strings; next cursor |
| `/chart` | instance, start/end, points | At most 800 real representative samples, bucket span/count/gap and observed price ranges |
| `/quality` | instance, start/end | READY/STALE/EMPTY fractions and internal observed-span holes; explicitly not whole recording coverage |
| `/export.csv` | instance, start/end | Raw paired seconds with all price/quantity/state fields, bounded chunked download |

No write/control endpoints, file paths or direct database download. The expected
future page URL is `https://demo-poly.dvirtechnologies.com/demo/#research`;
**it has not been deployed**. Navigation: מחקר → נתוני שוק.

Snapshot/catalog maximum range is 31 days; snapshot page limit 500 (UI 100),
catalog limit 100 (UI 50), chart limit 800 (UI 400). Cursor values are bound to
SQL parameters; clients must keep the same market/range between pages.
The frontend clamps chart requests to the selected instance's observed range,
while table and CSV retain the user's range. UTC filters are explicit; local
time display follows the browser's actual timezone. Long charts show labeled
representative dots and never connect buckets as if raw seconds were available.

## Resource limits

One research reader/thread at a time, no queued reader jobs. SQLite `mode=ro`,
`query_only`, 1MiB cache, mmap disabled, 50ms lock timeout; progress handler limits
SQL to 1.5 seconds and interrupts on cached resource pressure. HTTP waits at most
2.5 seconds. A timed-out kernel read retains its slot until it actually finishes.
Returned text payloads are limited to approximately 1MiB plus bounded JSON keys
and IDs; rows are read incrementally, never fetched as an unbounded list.
Chart buckets use indexed range aggregates rather than a full-range GROUP BY
sort in RAM. Resource checks use the existing cgroup/CPU/RAM guard plus cached
loop lag >100ms or queued decision processing delay/depth. These checks reject
research only; they never loosen or modify trading gates.

Global research allowance: 90 charged queries/minute, 429 with retry guidance.
One CSV download at a time, two starts/minute, one instance and at most 24 hours
(86,401 inclusive seconds), 128-row chunks, 30-second stream deadline. Subsequent
chunks share the same resource/reader slot guard without consuming the ordinary
90-query allowance. No transaction remains open across a slow client's network
wait; the upper time bound is capped at request time. Timeout/disconnection/
pressure abort a stream instead of silently returning a truncated successful file.
The browser download reports a failed transfer; retry with a smaller range.
No spool files, research deletion or email are involved.

Status remains available from cached actual state when research reads are
unavailable; durable values then carry `available=false` and a read error, never
invented zero/100% values. The raw DB/WAL/SHM size is distinct from the budget's
all-owned-files usage (including operator backups). Unexpected nested directories
or more than 64 files make the latter unknown until operator review.

## Storage and backward compatibility

The writer adds `market_index` and SQL indexes/insert trigger ONLY to the research
DB, with its existing application ID/user version 1. Original catalog/snapshot
column layouts remain intact. The trigger keeps the projection current even if
an earlier recorder binary inserts rows after a code-only rollback. No historical
rows are deleted or prices rewritten. A small legacy research DB can initialize
the projection once; more than 10,000 legacy rows or an interrupted index build
requires offline review. Failed initialization leaves the recorder stopped.
A DB that lacks the completed read-index marker is not served as empty data.

Every read reuses the mount/volume/ownership fence; aliases, a missing or replaced
SSD, a foreign DB or query failure produce a research-specific error. They never
enter the financial DB failure handler. The root-owned unmounted underlay and
optional drive configuration remain deployment prerequisites; they have not been
created. A configured path cannot create a fallback DB through these APIs.

## Quality semantics

The writer commits fixed-size six-family audit counters with each batch and
terminal run: observed eligible seconds, market-unavailable seconds, unknown
scheduler seconds, observed disconnected seconds and instance rollovers. Newly
inserted samples and already-present covered seconds are distinct, so a restart
in the same second does not turn an existing snapshot into a false loss. Saved
quality is taken from the actual existing row for a duplicate. Counters update
only after a successful transaction.

Family coverage uses covered/observed-eligible seconds for the latest persisted
run. It is unknown if eligibility was not audited, scheduler/loss evidence is
incomplete, the run was interrupted, or counts are inconsistent. READY and STALE
use the two stored token states per covered second. Market unavailability is
separate from eligible seconds lost. A disconnect shorter than the sampler's
one-second resolution can be unobserved; these are sampled disconnect durations,
not exact socket outage telemetry. Historical date filtering is provided for
instance charts/table/quality, while the six-family audit is explicitly labeled
as the latest saved run, not relabeled as a historical-range audit.

## Validation and remaining deployment gates

`tests/test_research_api.py` covers authentication, exact strings, time/market
filters, cursor order, 50,000-row bounded reads, indexed plans, multi-chunk CSV,
empty/foreign/disconnected storage, timeout slot retention, concurrent writer,
rollover and old-writer index compatibility. Existing financial isolation,
recorder/disk guard and UI suites remain required. Playwright exercises DB → API
→ desktop/mobile, CSV precision and raw-gap rendering inside the existing login.

`research/tools/read_benchmark.py` is an optional isolated fake-data measurement,
not a production script. Run from repository root with
`PYTHONPATH=.:./polymarket-collector python -m demo_v2.research.tools.read_benchmark`.
It compares short local API windows with and without a simulated 1Hz writer;
financial owner is idle, so this cannot establish production decision performance.

Before real deployment follow `RECORDER_STORAGE_PREFLIGHT.md` and the website
handoff report. Point-specific approval is still required for system-disk
16→24GiB expansion and a new physically reserved 20GB research image on the
existing Windows SSD. Preserve all backups and all existing SSD partitions/files.
Before any real pilot, obtain separate explicit approval and a representative
>=15-minute authenticated host+guest baseline, then compare frontend+API+writer
under similar decision load. No automatic RAM/CPU increase or continuous mode.
