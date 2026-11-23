# Research Excel email export

User-requested extension of the research page, 24 November 2026. Reuses the
existing recipient allowlist, authenticated session/CSRF, idempotency, single
manual-export queue, low-priority spawned worker, XLSX styling and SMTP transport.
No LIVE imports, financial DB reads/writes, recording controls or new dependencies.

GET/POST `/demo/api/v1/research/mail-exports`. GET returns the shared queue status
and exactly the same three recipients as trade exports. POST requires `recipient`,
UUID-v4 `request_id`, and `filters: {instance, start, end}` with integer Unix
seconds, inclusive endpoints, one safe instance ID and at most 24h. All recorded
rows in that scope are exported, not just the displayed table page. Both UP/DOWN
best bid/ask prices, quantities, quality and original UTC timestamps are retained;
prices use 0–1 units, explicitly labeled. No interpolation or fabricated rows.
Summary and chronological data use one query-only research snapshot. Exact
numbers beyond Excel's 15-digit precision become text; no spreadsheet formulas
are constructed from data. The popup reuses the existing responsive design.

An empty/missing research database, unavailable/fenced volume or resource pressure
rejects admission with 503. Only one job of either kind can run globally, existing
60s rate limit and terminal UNKNOWN/no automatic SMTP retry are preserved.
Research admission reserves 64MiB below the lower service memory high/max limit;
the child checks fresh cgroup headroom/events every 128 rows, plus volume identity.
A separate pre-SMTP margin accounts for attachment encoding. Cached pipeline
pressure is checked before enqueue and before spawn. No idle export worker is added.

Attachment is private mode0600 on the fenced research volume, at most12MiB;
build deadline30s, existing child address-space/CPU/wall limits remain. Actual
research disk free space must exceed its existing floor plus12MiB before enqueue.
Normal completion, send failure and worker recovery remove the temporary file
when that same volume is available. If disconnected, cleanup defers safely until
the volume returns/recovery runs; it never creates a fallback directory/DB on root.
Operational queue receipts remain in the existing private manual-export queue.
SENT means SMTP acceptance, not inbox delivery. No real test email was authorized
or sent; tests use fake transport only. Export remains unavailable until real
recorded research data exists and resource admission passes.

The pre-feature 15min production baseline describes the recorder/research page
release5795db5 with recording OFF; this addition does not activate recording or
change decision/accounting logic, VM RAM or cgroup limits. A later deployment
must recheck storage identity, OFF flags, service health and public static hashes.
