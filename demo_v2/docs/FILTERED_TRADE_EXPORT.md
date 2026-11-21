# Manual filtered DEMO trade export — 2026-11-21

## Scope and reuse

The user explicitly requested the existing DEMO UI be extended with a matching
modal and manual Excel mail action; this task-specific UI authorization takes
precedence over the historical backend-only frontend boundary. Recorder work is
separate and awaits approval of the BTC/ETH snapshot proposal.

| Capability | Existing source | Decision | Reason |
| --- | --- | --- | --- |
| Queue + child export pattern | LIVE trade_export_queue.py / scripts/email_trade_export.py | REFERENCE / ADAPT pattern | Keep heavy export outside HTTP/decision paths; no LIVE config, fills or adapters |
| SMTP/TLS | DEMO notifications.MailConfig | REUSE + optional attachment | Existing private DEMO mail configuration and one recipient per envelope |
| Filtering + KPI | api.read_model.TradeFilter, _selection, cohort_kpi | REUSE | Same exact Decimal/date/elapsed/movement cohort as the dashboard |
| Workbook | LIVE exporter uses openpyxl + authenticated account fills | REFERENCE only | DEMO reads its own DB; streaming native XLSX avoids a new runtime dependency |
| Modal + buttons | frontend app overlay and integration.css | REUSE / narrow extension | Same RTL layout, colors, controls and focus management |

No LIVE file/runtime/env/DB changes. No book recorder is included. No real trading
calls, new credential store, schema migration or financial-history write.

## User behavior

Button beside the trade-table controls: `ייצוא Excel במייל`. Opening it freezes
the shared cohort filters and shows the last table count, filter details and a
single-recipient choice from exactly:

- danielhershkovitz8@gmail.com
- str.shmuel@gmail.com
- dvir@dvirtechnologies.com

No recipient is selected initially; opening/refreshing/polling never sends mail.
Explicit Send queues a manual job independently of automatic notification opt-ins,
but the existing private DEMO transport-enabled gate must be true. No preference,
recipient subscription or SMTP value is changed by the export.

The file contains ALL matching trades, not just the visible page, plus a summary
and the frozen filters. The DB snapshot is taken when the worker begins, not when
the modal opens. Counts may have changed by then. Summary and rows use one SQLite
read transaction; the message and workbook state the snapshot timestamp. Times
are displayed in Asia/Jerusalem with original UTC timestamps on trade rows.
Prices are explicitly cents; cash amounts/fees are dollars. Historical fees are
exported as stored, never recomputed using today's fee configuration. The rule
name/version is the entry-time snapshot. IDs are text, numeric/date cells are
typed; values beyond Excel's 15-significant-digit numeric precision remain exact
text. Text cells are explicit inline strings, including names beginning with `=`.
Headers are frozen, columns sized, worksheets RTL and trades have an AutoFilter.

## API

Authenticated GET `/demo/api/v1/trade-exports` returns the three recipients,
transport-enabled boolean and last five operational receipts. POST on the same
path requires DEMO cookie, existing CSRF token and:

```json
{"recipient":"dvir@dvirtechnologies.com","filters":{"asset":"ETH","timeframe":"1h"},"request_id":"<UUID v4>"}
```

TradeFilter validates the exact shared predicate; unknown fields, limit and offset
are rejected. HTTP 202 means queued/previously accepted, not delivered. Same
user + request UUID + identical payload returns the same job; changing the payload
under the same key conflicts. Idempotency covers the last 100 stored receipts.
UI retries an uncertain HTTP submission with the SAME UUID and payload.

Statuses: QUEUED, BUILDING, SENDING, SENT, FAILED, UNKNOWN. SENT means SMTP accepted
DATA, not proven inbox receipt. SMTP/network uncertainty after entering SENDING
is terminal UNKNOWN and is never automatically re-sent. Interrupted BUILDING is
FAILED; interrupted SENDING is UNKNOWN. A restarted service may process an
unclaimed QUEUED request that the user already explicitly submitted.

## Isolation and limits

Private state directory: DEMO_DATA_DIR/trade-exports, mode 0700; state/attachment
files mode 0600. File locking plus atomic fsynced replacement protects the queue.
The job holds only normalized filters/recipient/operational status; no credentials
or message bodies. The worker receives only DEMO data paths and mail transport,
not auth/session settings. Its financial DB connection is mode=ro + query_only.
Generated XLSX files are removed after attempts and cleaned on interrupted-job
recovery; last 100 operational receipts are retained. Trade history is untouched.

One active export globally, at least 60 seconds between accepted new requests.
One spawn child, nice=19, 256MiB address-space cap, 120 CPU seconds, 240 seconds
supervisor wall limit. SQLite scan deadline 180 seconds, 2MiB connection cache.
Maximum 1,000,000 trade rows and 12MiB XLSX; oversized reports fail explicitly and
are never silently truncated/emailed partially. Queueing refuses critically low
free disk (<128MiB). These are bounds, not a guarantee of no latency impact; the
child remains within the existing DEMO service cgroup limits. No service guard or
resource limit is raised. No busy polling writes queue state while idle.

## Validation

Temporary/fake backend tests cover full-page export, exact shared filters,
summary/rows under concurrent writes, read-only DB, zero/empty data, decimal
precision, spreadsheet formula injection, limits, recipient whitelist,
idempotency/conflicts/rate limits, private permissions, duplicate worker claim,
SMTP MIME attachment with fake transport, unknown results/no resend, restart
recovery, cookie/CSRF and rejecting pagination fields. No real messages are sent
by tests. Local browser tests use disposable credentials/data and intercept only
the export mail API for explicit-send and desktop/mobile visual checks.

Deploy only an exact tested local commit through the existing guest controller.
The user selected VM-only deployment; do not push to public GitHub. Code rollback
must preserve current financial DB and private export receipts. An interrupted
SENDING receipt remains uncertain, never queued for retry on rollback/redeploy.

Pre-deployment validation: 493 backend tests, 27 frontend unit tests, TypeScript
checks, syntax/build checks and all four local browser scenarios passed. The new
modal was visually inspected at 1440px and 390px; action buttons remain visible
while filter/history content scrolls. A generated fake workbook was independently
opened with a bundled XLSX reader: 13 trade rows/26 columns, typed numeric/datetime
cells, literal formula-like rule name, RTL, freeze panes and filter all verified.
The spawn worker also passed under its real resource limits using fake SMTP.
Pinned-SSH checks confirmed the expected base release, ~4.40GB free and the
existing DEMO mail transport enabled. No SMTP settings or notification opt-ins
needed changing; no real verification mail was sent.
