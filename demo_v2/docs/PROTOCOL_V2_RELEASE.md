# Public Protocol V2 compatibility — 8 December 2026

Scope: DEMO simulation only. Base is deployed commit a7f7a4b99b113ccf85929b2208d3ce395900dc61.
No order/signing SDK, account permissions, redemption, fee policy, rule semantics,
WebSocket transport, book primitives, schema or LIVE change.

## Reuse map

| Capability | Decision | Implementation |
| --- | --- | --- |
| Public HTTP, WS and order books | REUSE | Existing endpoints, freshness/generation/fencing and parser |
| Discovery and outcome IDs | ADAPT | protocol.py selects IDs by version, maps named outcomes and validates uint256 mask |
| Official resolution | ADAPT | Same public Gamma endpoint; version-specific official status and immutable identity |
| Persistence | ADAPT | protocol_version in existing metadata_json; legacy rows default to v1 |
| Fault/recovery mail | REUSE | Existing SYSTEM_FAULT/SYSTEM_RECOVERY opt-in queue, dedup and transport |
| Trading/account SDK | DO NOT USE | No account API, signing or actual order operations |

## Identity and recovery

Explicit v2 uses positionIds only; explicit v1 uses clobTokenIds only. Missing
selected fields never fall back. IDs must be positive decimal strings <=uint256,
distinct numerically, with the declared protocol matching bits40..103.
UP/DOWN is determined by normalized outcome labels, independent of array order.

A missing/null version is inferred from ID structure. If both arrays exist and
imply different protocols, reject AMBIGUOUS_PROTOCOL_VERSION rather than guess
between precomputed V2 positions and legacy IDs. The inferred protocol must still
have its authoritative field; the other field is never used as a fallback.
Unknown declarations produce UNKNOWN_PROTOCOL_VERSION. Other explicit codes include
MISSING_OUTCOME_IDS, INVALID_ASSET_ID, ASSET_PROTOCOL_MISMATCH and
IDENTICAL_OUTCOME_IDS. Discovery distinguishes these from network failure,
missing current instance and unverified family. Repeated issues are deduplicated
in existing incidents and exposed in authenticated health.

Persist normalized protocol_version in metadata_json. instance_model restores it;
missing historical field means v1 without rewriting history. Upsert rejects a
protocol or token identity change for an existing instance. No schema migration.

Resolution requires closed=true, exactly binary 0/1 prices, the official status
resolutionStatus=resolved for v2 or umaResolutionStatus=resolved for v1, and the
same external/condition IDs, version and named outcome IDs as stored. Mismatch
raises RESOLUTION_IDENTITY_MISMATCH; positions are never closed on that evidence.

## Activity warnings

Noncritical diagnostic components, never new decision gates:

- market_availability: NO_MARKETS_WHILE_SCHEDULED after180 seconds of observed
  samples with scheduled enabled rules and no current fresh-discovery market
  matching any of them. Partial family failure remains separately visible in discovery.
- entry_activity: NO_ENTRIES_WHILE_ELIGIBLE after300 accumulated sampled eligible
  seconds for a rule without a committed new entry. Eligibility includes existing
  market/health/stability, schedule, window, remaining frequency and underlying
  filters. Pauses do not accumulate; disabled/out-of-schedule rules reset. An
  observed new OPEN effect resets that rule. Short rollover gaps pause the clock.
  No entry warning is proof that the exact trigger occurred; the mail says so.

Timers count at most one second per sample, excluding process downtime/stalls.
They reset on process restart. Existing notification debounce adds30 seconds for
fault delivery and10 seconds for recovery. Authenticated pipeline.activity shows
timers and affected rule IDs. Health/incidents work regardless of email opt-in;
email requires existing enabled preferences, SYSTEM_FAULT subscriptions and the
private transport gate. Do not silently enable or change recipients/preferences.

No RTDS/ws-live-data price consumer exists in demo_v2. Underlying research uses
Binance public HTTP; market prices use public CLOB WS. No PolyBolt dependency added.

## Preparation and approval boundary

Commit and push this branch. Prepare a checksummed local bundle without remote
staging or promotion:

    python3 demo_v2/deploy/vm/controller.py deploy --sha COMMIT --output NEW_LOCAL_BUNDLE --prepare-only

This exports committed source, builds frontend from that export and downloads the
pinned wheel closure. All packaging completes on the host. The guest is read only.
User approval is mandatory before upload/update/service operations.

After approval, verify the saved manifest/artifact hashes and previous release,
upload the prepared directory over the controller's pinned SSH options and run
its update_release.py with the recorded manifest checksum and --research-backups.
The existing updater creates a NEW immutable guest releases/COMMIT tree, installs
pinned wheels offline, tests disposable startup as the service user, makes two
quiescent private backups on the separate research volume, checks preservation,
atomically promotes current and automatically rolls code back on failure.
Never edit installed code, use the retired host writer, or restore stale DB state.

Preflight backup free-space gates may refuse deployment. Do not prune history or
lower reserves to bypass them. Recheck actual guest storage before approval.

## One-command rollback, prepared before promotion

Use controller SSH_OPTIONS and TARGET for strict pinned SSH. Remote command:

    sudo -n env PYTHONPATH=/opt/polymarket-demo-v2/releases/COMMIT/app:/opt/polymarket-demo-v2/releases/COMMIT/app/polymarket-collector /opt/polymarket-demo-v2/releases/COMMIT/venv/bin/python -m demo_v2.deploy.rollback_release --expected-current COMMIT --target a7f7a4b99b113ccf85929b2208d3ce395900dc61

rollback_release uses the same /run/lock/polymarket-demo-v2-deploy.lock as the
updater, checks exact current/target identities and identical schema, stops only
the guest DEMO service, atomically switches code and starts/checks liveness.
Startup failure restores the previous current code. It never restores a DB,
deletes history, changes configuration or starts the host writer. Returning to
the old release restores the known pre-V2 behavior, so V2 entries stop again.

After approved deployment, verify current SHA/service identity, unchanged private
settings/serials/history,21 current families, both outcome prices, live freshness,
rollover, the first naturally eligible new simulated entry, and official resolution
of a new V2 position. Public resolved samples before deployment prove the parser,
not a postdeployment financial action. Never force a trigger or replay downtime.

## Preparation evidence (8 December2026, before deployment)

- Baseline deployed revision:622 Python tests passed in35.22s.
- Candidate:669 Python tests passed in34.40s;32 frontend Node tests passed.
  One obsolete V2-rejection parameter became positive V2 coverage. Synthetic V1
  fixture IDs now contain a nonzero bit in40..103; no fee assertions weakened.
- Explicit public probe:21/21 current families,42 correctly identified public
  order books,3 resolved V2 samples (BTC5m,ETH5m,SOL15m) with official status and
  stored-winner checks. JSON evidence is generated outside source control.
- Schema checksum equals installed release:
  1a6ca37f442304cb7d6c14a6844ad1b5d192851dc0e3059f80723230d3047841.
- Guest current still a7f7a4b99b113ccf85929b2208d3ce395900dc61,
  active since3 December06:25:38UTC,NRestarts=0. No guest mutation performed.
- Predeployment storage gate is currently BLOCKED:DB2,185,187,328bytes;
  two backup estimate plus4GB reserve requires8,907,245,568bytes; research volume
  free6,798,004,224bytes, short2,109,241,344bytes (about2.11decimalGB).
  Root free6,017,388,544bytes exceeds the separate4.5GB minimum at inspection.
  Add reviewed capacity or arrange approved retention elsewhere; remeasure. Do
  not prune research/backup history or lower the reserve as part of this fix.
- Existing notification preferences are disabled. New faults remain visible via
  health/incidents; email delivery remains off until explicitly enabled by the
  operator. No recipient/private mail configuration was changed.
- After approval, rollover/first new entry/first new financial resolution remain
  mandatory runtime checks, distinct from the read-only predeployment probe.

## Full-catalog discovery cost

With V2 enabled all21 families return current/future instances. The old runtime
sent one writer command per instance; each command refreshed every active engine
and serialized the entire historical count projection. On the retained history,
26,216 counts serialize to2.83MB (read27ms, pickle11ms in a read-only probe), before
multiple engine refreshes and commit I/O. Repeating this for the full discovery
cycle can exceed the unchanged1-second decision queue guard.

Discovery now sends one explicit upsert_instances command. All existing market
identity/protocol/collision checks run in one atomic DB transaction, followed by
one normal owner refresh/projection. A failed identity rolls the entire cycle
back. Public WS/order books, freshness limits, stability, rules, fees and engine
observation/financial semantics are unchanged. Temporary-DB tests cover21 families
in one RPC and rollback on conflicting immutable identity. Deployment must still
use an immutable committed release and retain current financial history.
