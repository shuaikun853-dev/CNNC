# Unified Local Fallback Design

## Scope and evidence

Production runs from `E:\.A中核运维\cnnc-prod-runtime` at audited HEAD
`8bb7966e698e0aaad0f3a68ef3aaf90525650100`. The 2026-09-28 13:00
STEP1 tick recorded two pending local fallbacks and zero claims or successes.
Development occurs in an isolated E-drive worktree. No code change in this
project is itself authorization to deploy, run a live crawler, or edit a
Scheduled Task.

Two workflows retain separate state databases. They share only read-only site
capability data, pinned crawler execution, risk classification, and an OS-level
global crawler lock. The existing eight-site incremental STEP1 scope remains
fixed. Customer prewarm may use those pinned sites, `zdet`, and the existing
Staples executor, each gated independently from STEP1.

## Shared crawler boundary

`LocalCrawlerCapability` owns `mall_key`, normalized `site_code`, exact hosts,
`executor_kind`, and separate `step1_enabled` / `prewarm_enabled` flags. An
adapter appearing in a release must not automatically enable either workflow.
The multi-site executor uses only the clean, exact pinned release
`9e4c1c1b182adcf3776a8ae5fcbbd6ba59a5911b`. Preflight confirmed that
the existing fixed STEP1 production Python imports the zdet adapter, so both
executors use the same `DEFAULT_CRAWLER_PYTHON` configuration source. Staples retains
its existing local executor. Missing production-ready capability yields a
`SCRIPT_MISSING` classification, not a generic manual action.

Every CNNC caller of these executors takes the same E-drive `ProcessLock`
before launching a child, holds it through output reconciliation, and returns
`LOCK_BUSY` without a request or spin when it cannot acquire the lock. Lock
order is STEP1 day lock (when applicable), global crawler lock, then a
site-specific lock. A risk-stop/403/429/challenge/login result stops the
relevant batch with no automatic replay or evasion.

## STEP1 state machine

Time-based eligibility for healthy/in-flight remote work is unchanged:
daytime 60 minutes, 17:00-18:00 two checks at least 3 minutes apart, and
immediate after 18:00. A terminal exact-URL failure can become eligible
immediately, but `MANUAL_REQUIRED` alone is not proof. Identity conflict,
contradictory evidence, unknown submit identity, and remote-check failures
remain fail-closed.

The final remote safety check returns one explicit outcome per crawl-work ID:
`REMOTE_RESULT_WON`, `SAFE_FOR_LOCAL`, `REMOTE_STILL_ACTIVE`,
`SUBMIT_IDENTITY_UNCERTAIN`, or `REMOTE_CHECK_FAILED`. It uses read-only remote
queries, exact mall/URL identity, and persists a valid remote price before any
local claim. Only `SAFE_FOR_LOCAL` may claim. The result is revalidated before
child launch; a successful remote result always wins. A local success retains
the old remote job as historical evidence and uses existing
`complete_local_fallback()` and `remote_job_is_closed_by_local_fallback()`.
STEP1 keeps `PRICE_IS_ZERO` as a valid page-price result.

For `SUBMIT_UNKNOWN`, a `FOUND` exact reconciliation restores remote identity.
Only conclusive `NOT_FOUND` increments the durable counter toward the existing
dead threshold of four. Errors, incomplete lookups, and identity conflict do
not count. At threshold, another fresh exact check must still prove absence
before `SAFE_FOR_LOCAL`; supported sites prefer local over a new remote POST.
No automatic local claim occurs merely because the submit is old. The
harvest-only path may execute this already-authorized local fallback after its
remote sweep, within its existing time and lock budget; it still never creates
new remote work or finalizes.

## Customer prewarm state machine

Every pass first resolves the current shared-cache hit using the existing
`lookup_url` and alias rules (including jslink-to-nbdeli). A valid hit ends
the candidate as `CACHE_HIT` with zero crawler calls. A hit means usable
customer-prewarm evidence; new local successes require a finite price greater
than zero. The shared cache writer rechecks for a newer remote win before
making local evidence current.

Staples `STAPLES_PENDING` must be backed by its existing durable local job and
bounded runner. Mapped remote candidates enter local work only after exact
terminal no-result/failure, or conclusive unknown-submit absence at the same
four-check threshold. `ROUTING_BLOCKED` enters local work only if a separately
enabled, production-ready host capability exists (zdet is the first case).
Unsupported hosts are `SCRIPT_MISSING`; true identity conflicts remain manual.
The new non-Staples local ledger is keyed by `(mall_key, lookup_url)`, not by
document, and records claim, attempt, pinned revision, output, and terminal
reason. Candidate status becomes `CACHE_HIT` through normal cache absorption,
not by rewriting remote history. For locally supported dead remote jobs, local
handoff precedes redispatch. Suning remote routing requires separate proof
against its existing sourceId and production adapter; Colipu migration is not
part of this fix.

Because the existing prewarm dispatch task has a five-minute execution limit,
the local runner is a separate bounded scheduler command. Code and preview
registration can be delivered now, but installation/enabling is a later user
decision. No production Scheduled Task is edited by this work.

## Projection, tests, and release

STEP1 Dashboard displays a job whose linked crawl work is all valid and at
least one local success as `本地兜底已完成`; it retains remote status/error and local
revision/time in detail. Unresolved `SUBMIT_UNKNOWN` names remote submission
identity, reconcile count, threshold, and next action. Prewarm distinguishes
queued, running, successful, failed, and missing-script work; a pending
candidate without a job is not called running.

TDD first reproduces the 2026-09-28 Nbdeli/YCW cases using fixtures and fake
executors, then covers terminal/unknown races, cache aliases, Staples, zdet,
Comix, lock contention, risk stop, zero-price distinction, and both Dashboards.
No test calls a live merchant site. Related suites and a tolerable full suite
run with all temporary and cache paths on E. Production activation and any
live canary require a separate explicit decision.
