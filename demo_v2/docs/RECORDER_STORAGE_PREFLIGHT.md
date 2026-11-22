# Recorder storage and performance preparation — 2026-11-22

This is a reviewed preparation plan, NOT an applied infrastructure change.
The source continues b765fc6. Never enable a real-market pilot from this document
without a separate explicit approval. No new resolution collector is needed.

## Reuse / adaptation map

- REUSE the existing recorder, shared public shards, financial owner, subscriptions,
  rollover, Decimal book state, bounded queue and official-resolution observation.
- ADAPT ResourceMonitor: read the current service's unified cgroup memory.current,
  memory.high/max and memory.events (including children, cache and exports).
  Optional pressure/cpu/io counters stay cached. Missing cgroup does not change
  trading readiness; it prevents admission of research.
- ADAPT research preflight: expected private guest mount + Linux filesystem ID +
  separately provisioned volume marker, checked by the disk thread before opening
  SQLite/lock files and on each admission. No host folder is shared with guest.
- ADAPT watchdog: >2s without writer progress stops sampling without joining the
  disk thread. Existing queue-full/slow-write/CPU/floor/budget guards stay enabled.
- REUSE existing filtered-export implementation; do not invoke SMTP to measure it.
- No LIVE changes, financial migration, new feed or decision-model change.

## Disk findings (read-only)

Physical host: SanDisk SATA system SSD, nominal 256GB, root filesystem ~181.9GB
free. External Kingston SA400S37480G, nominal 480GB, USB UAS currently negotiated
at 480Mbit/s (USB2), NOT the empty USB3 controller. Main NTFS3 partition has
478,782,894,080 total bytes and 199,809,093,632 free at observation.
Windows/Users/Program Files exist; treat every existing file as important.
Do not format/repartition, delete data, or alter the existing Windows volume.
SMART capability is reported but cached SmartUpdated=0 and bad-sector count=-1:
no current health verdict. No fresh SMART tool/self-test was run.

250GB is a ceiling, not available capacity. Do not create a sparse 250GB image.
For a pilot prefer a new physically reserved 20,000,000,000-byte raw image on
this SSD; real reservation/support must be checked and failure must abort rather
than silently use thin allocation. Keep >=20GB physically free on its host volume.
A future <=150GB data budget could fit after a separately reviewed larger image
(~170GB), leaving about 30GB on current host volume, subject to remeasurement.
No such image has been created. A full 250GB budget does not fit currently.

## Changes requiring human approval before execution

1. A maintenance window, guest financial state backup and stopped-VM image backup.
   Verify both privately, do not print credentials or replace current financial
   state with a stale backup. Keep current host writer guarded/stopped.
2. Grow only the VM system qcow2, e.g. 16GiB ->24GiB, from free internal SATA
   storage, and grow the guest partition/filesystem after verifying exact layout.
   No RAM/vCPU change. Do not shrink as rollback. Preserve latest financial state.
3. Create only the new 20GB image file on the external SSD after identity,
   current free-space, filesystem consistency and Windows-shutdown checks.
   Validate narrow file ACL for the QEMU service on this NEW file only.
   /run/media/dvir is currently restricted: do not grant broad traversal into
   Windows data. Prefer a root-managed bind of just the new image file into a
   private host QEMU path; the unmounted placeholder must be root-owned mode000.
   No directory sharing/passthrough of the physical SSD to guest.
4. Add an optional dedicated virtio data disk with a bounded separate IOThread.
   Research disk only: werror=report,rerror=report, never ignore errors or pause
   the whole VM for research ENOSPC. Validate supported cache/direct-I/O options
   on NTFS3; do not silently switch to unsafe cache. Preserve root drive settings.
   QEMU startup must check the SSD identity and file bind mount; if absent OMIT
   only research disk, boot DEMO's existing system disk normally.
5. Format ONLY the new blank virtual disk ext4 inside the VM after positive
   device identity verification. Never format /dev/sdb or any existing partition.
   Guest mount by verified filesystem UUID, optional/no-fail, independent from the
   financial app. Research mount/device failure must never stop the app unit.
6. Before mount, create an EMPTY underlying guest mountpoint root:root mode0555,
   with no writable fallback data directory. After mount create private data
   directory owned by the app user. Do not use StateDirectory to recreate it.
   This OS boundary is required to prevent WAL/SHM creation during an unmount race;
   a metadata fence alone cannot provide that guarantee.
7. Add only optional narrow ReadWritePaths=-<research data> to app sandbox.
   Never require the research mount for app startup. Provision ownership marker,
   random volume marker, pin fsid, mountpoint, and mount-unit filesystem UUID.
8. Recheck enough guest SYSTEM free space for TWO full current financial backups
   plus 4GB safety floor, release artifacts and ongoing writes. Only then deploy
   the exact tested commit with research OFF. No bypass of existing controller.
9. Verify as actual service user in its mount namespace: correct mount works,
   absent/read-only/replaced mount fails; underlay cannot create DB/WAL/SHM;
   data-disk I/O failure does not pause QEMU or financial service. Use a disposable
   image/namespace first, not physically unplugging a mounted Windows data disk.

QEMU reports vs stops are distinct actions: see [official invocation docs]
(https://www.qemu.org/docs/master/system/invocation.html) and [IOThreads]
(https://www.qemu.org/docs/master/devel/multiple-iothreads.html).
No QEMU/unit/fstab/mount/ACL/image change above has been executed.

## Production configuration after approval (keep OFF)

- DEMO_RESEARCH_ENABLED=false; default stays false after service restart.
- DEMO_RESEARCH_STORAGE_APPROVED=true only after storage verification.
- DEMO_RESEARCH_MOUNT=/var/lib/polymarket-demo-research
- DEMO_RESEARCH_DIR=/var/lib/polymarket-demo-research/data
- DEMO_RESEARCH_FSID=<decimal os.statvfs(data).f_fsid inside app namespace>
- DEMO_RESEARCH_VOLUME_ID=<UUID matching data/.demo-research-volume-id plus LF>
- data/.demo-market-research contains DEMO_OBSERVED_MARKET_RESEARCH_V1 plus LF.
- MODE=pilot, BUDGET_BYTES<=200000000, DURATION_SECONDS<=86400.

Volume/cgroup checks default REQUIRED. The direct Python config exceptions
require_volume=False/require_cgroup=False exist for controlled fixtures only;
there is no environment switch to disable these checks. A missing disk is a
recorder fault, not an app-startup failure. A mount-ID change stops the run and
requires review even if the same volume is mounted again. Do not reset pilot
control rows to bypass an expired window. No in-process auto restart after fault.

Cgroup admission requires >16MiB headroom below the lower finite high/max limit,
plus fresh telemetry. New high/max/OOM events stop research on the next sample;
sustained runtime pressure also stops it. This does NOT change kernel limits.
RSS remains secondary. Guest telemetry cannot observe the physical host QEMU
cgroup: monitor that separately, and do not approve a pilot while it lacks margin.

## Performance evidence and pilot plan

Current VM baseline is passive, recorder absent: ~60s/31 samples; no production
export or authenticated history/queue probes were triggered. Liveness alone
cannot establish decision/event performance. The scoped io.stat file is absent;
guest block-device stats and PSI are separate, explicitly broader measurements.

Isolated test: actual spawned DEMO owner/FIFO consumed all 500 fake observations
while research write waited on an Event. Research watchdog stopped sampling;
owner remained alive, IPC succeeded, and no position was created. This is a
failure-isolation check, NOT a guarantee about real market throughput/latency.

Before approved pilot collect at least 15min baseline at comparable market/rule
load: authenticated cached pipeline (queue delay, age, rejects, owner processing,
loop lag), guest and physical-host cgroup current/events/PSI/CPU/I/O, request
latencies for trades/KPI as well as liveness, active exports and DB size.
Repeat during pilot; compare matching periods rather than unrelated averages.
Do not send a real email to stress-test export. A controlled local XLSX-only
exercise and cgroup child-memory tests precede any explicitly approved full test.

The original synthetic growth benchmark is still only an estimate (~323MB/day).
No new physical SSD throughput/durability or combined production export benchmark
was performed. Until storage AND resource margins pass, do not enable recording.

After stopping approved pilot:
python -m demo_v2.research.pilot_report --root <private data directory>
outputs streaming JSON Lines for per-family observed-span coverage, per-token
READY and valid-EMPTY counts/fractions, runs/stops and gap reasons. Empty is valid but
not executable liquidity. Initial/trailing absence must also be compared with
run timestamps and unavailable-market counters, not hidden by observed-span
coverage. Counter family_sampled_seconds counts captured cycles, not durable
rows; the SQL report is authoritative for written rows. Recovery metrics are
observed at one-second cadence; provider reconnect counts capture shorter
reconnects, but cannot reconstruct unobserved source data.
