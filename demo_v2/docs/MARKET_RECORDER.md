# BTC/ETH observed top-of-book recorder

Authorization: 2026-11-22, implementation and isolated tests only. Default OFF.
No live pilot, permanent recording, new provider, trading changes or public push.

## Existing-code-first map

| Capability | Existing source | Classification / action |
|---|---|---|
| Verified recurring identities / rollover | GammaDiscovery, current_instances | REUSE; only unique current verified BTC/ETH 5m/15m/1h |
| Public socket / generation fencing | MarketDataPool, PublicMarketWS | REUSE same shards; union research demand |
| Coherent prices and quantities | OrderBookState cached top + level dictionaries | REUSE synchronously on socket event loop, no await or depth copy |
| Decision observations / accounting | MarketObservation, DecisionWorker | unchanged, no added quantity fields |
| Official outcome | GammaResolution evidence | REUSE verified evidence already obtained; separate research link, unresolved remains explicit |
| Persistence | SQLite WAL patterns | ADAPT into independent research directory/database; no financial migration |
| LIVE execution / strategy adapters | LIVE | DO NOT USE |

## Storage and lifecycle

Single research.sqlite3, WAL, minimal primary key (instance_id, second), no daily
rotation: one market can span midnight without a cross-file join. Prices and sizes
are JSON decimal strings in UP/DOWN columns; missing values JSON null. Source
exchange/receipt milliseconds refer to depth-bearing book state (not newer
advertised quotes with possibly older quantities). Capture is one synchronous
bounded six-market copy on the event loop. Disk writes run in a dedicated thread.
No event callback writes disk. A bounded queue holds at most 8 cycles.

OFF creates no files, thread or recorder subscriptions. Startup must explicitly
configure an existing private dedicated directory, approved storage and enabled
pilot. Stop/fault drops only recorder demand on next demand refresh. No in-process retry or resume on
storage faults. A separately enabled service restart begins a new run within the durable pilot window;
interrupted runs are marked INTERRUPTED and no historical samples are fabricated.

Unique UTC-second keys suppress duplicates, including backward wall-clock steps
and restarts. Cadence uses monotonic deadlines and skips elapsed intervals.
Missed cycles/sample counts, quality counts, gaps, stop reasons and worker latency
are visible through pipeline health and durable run records when storage works.
A disk failure can prevent its own last fault from persisting; RAM health remains.

Budget includes every file beneath the dedicated directory (including WAL, SHM,
backups/work files). No deletion. 70/85% warnings; reserve 8MiB before each bounded
transaction, SQLite max_page_count, WAL checkpoint each batch. Physical free-space
floor is 4GB on both the research filesystem and protected financial filesystem. Pilot always <=24h and <=200MB (decimal); overall ceiling
250,000,000,000 bytes. Reserve is conservative, not a filesystem quota: for hard
isolation provision a dedicated bounded volume and keep other writers out.
Only operator-created dedicated roots are accepted; no symlinks or hard links.

Official outcome linking is best effort from verified existing resolution flow;
markets without held positions may remain unresolved. An offline authenticated
operator may later import verified OfficialResolution using link_resolution;
no outcome is inferred from price. No added remote polling in this task.

Read history with ResearchStore.history(root, instance_id), streaming by second.
Use ResearchStore.backup(config, destination) (SQLite online backup), never copy a
running main file without WAL. The destination must remain inside the research
root and its growth counts against the same budget; stop recording first and
reserve enough budget/free space before invoking an operator backup.

## Operator configuration (documentation only; do not execute without approval)

No settings have been installed. Future operator must provision a separate private
root writable by the app service, with marker `.demo-market-research` containing
exactly `DEMO_OBSERVED_MARKET_RESEARCH_V1` plus newline, and permit only that root
in systemd ReadWritePaths. Marker prevents accidentally initializing a foreign DB.
Existing DB must match SQLite application_id 1146245715 and user_version 1.
Research root cannot contain/be contained in the financial data directory.

For an explicitly approved pilot: DEMO_RESEARCH_ENABLED=true,
DEMO_RESEARCH_STORAGE_APPROVED=true, DEMO_RESEARCH_DIR=<dedicated root>,
DEMO_RESEARCH_MODE=pilot, DEMO_RESEARCH_BUDGET_BYTES<=200000000,
DEMO_RESEARCH_DURATION_SECONDS<=86400. Physical floor cannot be reduced through
environment. To disable, set ENABLED=false and restart through approved deployment
workflow; data stays. Internal stop/fault removes research demand within 250ms.

Future separately approved permanent operation can configure MODE=continuous,
budget <=250000000000, finite duration chosen by operator. No such authorization
or configuration has been applied. Both modes stop and require operator action;
service restart is a new recording run only if ENABLED is still explicitly true.
After an unattended process restart, prior incomplete runs remain INTERRUPTED.
The first pilot start/duration are durable. Restart cannot reset its 24h window
or consumed duration; interrupted runs reserve eight seconds conservatively.
An expired pilot root requires operator review; never clear its control records
merely to re-enable it. A new separately approved pilot needs a new private root.


The sampler reads cached ResourceMonitor telemetry (no synchronous proc/file reads).
Three consecutive one-second checks of runtime-machine CPU >=85%, RAM >=90%,
summed backend+decision-owner RSS >=384MiB, or missing/stale (>6s) telemetry stop
research only. In deployment runtime-machine means the guest, not the physical
host. Process RSS is not total cgroup usage and excludes export subprocesses.
These are conservative admission guards, not changes to OS cgroup limits.
Writer batches are <=6 pairs and <=64KiB serialized; three consecutive >1s writes,
three delayed sampler cycles or the first queue-full event stop recording.
Warnings are health diagnostics, not automatic emails or newly created UI.
Write-failure gaps are conservatively uncertain if SQLite committed before a
checkpoint error; unique keys and readback distinguish actual durable rows.

Validation measurements are controlled fake fixtures only, including shared
100-level books, realistic-length market IDs and rollover. ASGI `/health` request
latencies are in-process probes without real-network/auth/financial-history load.
Guest performance and larger real-world order books still need the approved pilot.


## Follow-up storage/performance preparation

See RECORDER_STORAGE_PREFLIGHT.md (2026-11-22) for the discovered used NTFS/USB2
SSD, approval-required image/mapping/resize plan and checks against fallback.
Production now requires a pinned dedicated ext4 guest mount and real cgroup
admission. These additions reuse this recorder; no new feeds or resolutions.
No infrastructure or pilot has been activated by the preparation task.


## Current backlog admission correction — 2026-11-24

Research reads/sampling now inspect current `DecisionStream._published_at`
(count >=256 or oldest queued age >half the unchanged decision deadline),
owner liveness and event-loop lag >100ms. They do not infer work from the retired
FIFO's None wakeup sentinel or historical `last_queue_delay`. Decision FIFO,
sequence/freshness fences and displayed incident counters are unchanged.
A real backlog skips the entire capture/write-offer cycle without backfill;
three consecutive pressure cycles still stop research. Other native memory,
cgroup, CPU, stale telemetry, disk/fallback/budget/write-stall guards are retained.

The root-controlled latch `/run/polymarket-demo-research.stop` stops research only
at its next cycle and prevents start while present. It requires no app restart.
Do not remove it automatically after any safety stop. An already-used pilot DB
refuses a new writer with PILOT_REARM_REQUIRED, including after an app/process
restart. Existing data is retained. This supersedes the earlier pilot restart
behavior above; continuous storage recovery tests remain distinct. No production
CONTINUOUS activation is authorized. Operator activation must also reset ENABLED
on disk to false after the current process has consumed the approved setting,
so a later app restart cannot silently re-enable research.

## Warm pilot control — 27 November 2026

The operator may now start the already-warmed application recorder without an
app/decision-owner restart. Keep private `DEMO_RESEARCH_ENABLED=false` on disk.
An operator-managed guardian/watchdog and a fresh >=15-minute authenticated OFF
baseline remain prerequisites. This changes activation only; all native resource,
storage, freshness, one-writer, budget/duration and no-backfill checks remain.

`/run/polymarket-demo-research.control` accepts one bounded JSON command, published
atomically by guest root with mode0644. No web write route is added. Required
fields: `version:1`, lowercase UUID hex `request_id`, `action:START|STOP`, integer
`pid`, integer `process_start_ticks` (Linux stat field22), exact guest `boot_id`,
and `issued_monotonic` no more than30 seconds old and never in the future. Only a
root-owned regular single-link file without group/other write permission is read;
symlinks/FIFOs/oversize/duplicate JSON keys/unknown fields are rejected.

START changes only the existing recorder's in-memory enabled flag and creates its
sampler task. The same object remains connected to research reads, export guards,
resource callbacks and subscription demand. Financial state/decisions are not
reloaded. Only one START attempt is allowed per application process, even if
resource admission rejects it or a later safety stop occurs. STOP affects only
research. No command clears a stop event, removes the root stop latch or rearms a
used pilot database. Requests bound to an old PID/start time/boot cannot replay.

The authenticated read-only status adds a `control` object with `available`,
`start_attempted`, `last_request_id` and fixed `result` codes. Runtime ACTIVE/OFF/
STOPPED and actual durable rows remain the recording source of truth; accepted
control alone never proves recording. A separately approved operator retry must
preserve/inspect earlier attempt evidence and safety latches before preparation.
