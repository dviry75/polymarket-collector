# DEMO V2 — Validation Matrix

Warm research control: root-only regular single-link bounded file, no writable
group/other permissions, exact PID/start ticks/boot, fresh monotonic timestamp,
canonical UUID, no duplicate/extra fields or symlink/FIFO. One START attempt even
after rejection; no rearm after safety stop. Native memory/queue/storage gates
remain. Start/stop recording with identical decision-owner PID and financial
state; read API must follow the same recorder object; no public control writes.

Entry: 0.75→0.74 with trigger 0.74 = one entry; 0.75→0.73 = none; repeated 0.74 = no retrigger; 0.74→0.73→0.74 = new trigger if frequency remains.

Frequency: default 1; frequency 2 allows two entries while first can remain open; shared UP/DOWN; resets next market instance.

Schedule: Asia/Jerusalem, multiple ranges, cross-midnight, none=24/7; schedule off blocks new entries only.

Internal windows: correct 5m/1h relative timing; none=full market; requires both general + internal eligibility.

Lifecycle: edit affects new positions only; disable/delete stops entries only; open positions keep snapshot; historical attribution preserved.

TP/SL: SL 0.66 with 0.68→0.63 exits 0.63; TP 0.96 with 0.94→0.97 exits 0.97; no artificial threshold fill.

Resolution: winner 1.00; loser 0.00; no fake sell.

Disconnect: missed trigger/TP/SL during gap not backfilled; first fresh snapshot can trigger; verified resolution can close existing position.

Dynamic listening: no eligible rule + no open position => no listening required; eligibility resumes => subscribe; open position keeps monitoring.

Underlying filter: percentage/absolute movement; >/< /between; direction modes; stale required data blocks entry; observations/provenance persisted.

Fees/accounting: min 5 shares; gross vs net shares preserved; buy/sell flat cash fees=0.068 each; shares unchanged; signed sale credit may be negative; resolution does not invent sell fee; global wallet starts zero and may go negative; per-rule ledger correct; P&L reconciles.

KPI: positive/negative based on closed net P&L; break-even excluded; filters align table/KPI; total fees reconcile.

Health: socket open but stale data != READY; missing exact exchange fee data does not block entries; invalid flat configuration fails startup; stale required underlying blocks affected entries; reconnect/re-subscribe; return READY only when healthy; no backfill.

Isolation: separate DEMO DB/config/service; no path to real adapter write methods; tests never source prod trading env; reset cannot affect LIVE.

SL delay: opt-in false default; enabled requires SL. Before30s no SL; exactly30s
fresh bid can close at observed price. Early dip then recovery does not close.
TP/resolution remain immediate. Independent concurrent entry timers, immutable
entry versions after edits/disable, restart from persisted entry time, stale
quotes rejected and legacy versions immediate. Both direct/cached engines and
desktop/mobile create/edit persistence must pass.

26 November follow-up: delay is now user-selectable with strict integer
`stop_loss_delay_seconds` from 1 through 3600, default 30. The enabled toggle
remains false by default. The selected duration is immutable per entry version;
all boundary, freshness, concurrent-position and no-backfill semantics above
apply to the chosen duration. UI shows seconds beside the SL field.
