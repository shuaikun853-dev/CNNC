# Unified Local Fallback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Do not use subagents for this production change.

**Goal:** Make proven remote failures and supported prewarm links reach a pinned local crawler without duplicate requests or false manual states.

**Architecture:** STEP1 and customer prewarm retain independent business stores. A small read-only capability registry, a pinned executor, and one cross-process lock are shared. Each workflow owns its own eligibility, claim, settlement, and projection rules.

**Tech Stack:** Python 3.14, SQLite stores, openpyxl, PowerShell scheduled runners, pytest.

**Spec:** `docs/superpowers/specs/2026-09-28-unified-local-fallback-design.md`

## Global Constraints

- Develop only in `E:\CodexProjects\cnnc-local-fallback-20260928`; production stays at audited HEAD until separately authorized.
- Do not commit, push, deploy, edit production databases, or change Windows Scheduled Tasks without explicit user request.
- Do not launch a real crawler or merchant request from tests. Use fake executors and fixed fixtures.
- All generated files, Python caches, pytest temp directories, and child temp paths stay on E.
- The pinned crawler must remain clean at revision `9e4c1c1b182adcf3776a8ae5fcbbd6ba59a5911b`.
- No CAPTCHA/WAF/login/403/429 evasion or automatic risk-stop retry.
- Preserve STEP1 `PRICE_IS_ZERO`; customer-prewarm local success requires price greater than zero.

---

### Task 1: Capability and Global Lock

**Files:**
- Create: `app/services/local_crawler_capability.py`
- Create: `app/services/global_crawler_lock.py`
- Modify: `app/services/incremental_local_fallback.py`
- Test: `tests/test_local_crawler_capability.py`, `tests/test_incremental_local_fallback.py`

**Interfaces:** `capability_for_url(mall_key, url, workflow) -> LocalCrawlerCapability | None`; `global_crawler_lock(runtime_root) -> ProcessLock`; executor returns `LOCK_BUSY` without creating a child if acquisition fails.

- [ ] Write RED tests for the fixed eight STEP1 sites, prewarm-only zdet, Staples executor kind, unsupported host, pinned revision, and two independent processes contending for the same lock.
- [ ] Run those tests and record the expected failures before implementation.
- [ ] Add a frozen capability record with exact host matching and per-workflow enable flags; use the existing `ProcessLock` for one canonical runtime-root lock path.
- [ ] Route the STEP1 child executor through the shared lock for the full child/output-reconciliation lifetime; defer unstarted claims without charging an attempt on `LOCK_BUSY`.
- [ ] Run the new tests and existing `tests/test_incremental_local_fallback.py` green.

Example contract:

```python
assert capability_for_url("zdet", "https://b.zdet.net/mall/item?id=1", "prewarm") is not None
assert capability_for_url("zdet", "https://b.zdet.net/mall/item?id=1", "step1") is None
assert capability_for_url("ycw", "https://evil.example/item/1", "step1") is None
```

### Task 2: STEP1 Failure Eligibility and Final Remote Outcome

**Files:**
- Modify: `app/services/incremental_local_fallback.py`
- Modify: `app/workflows/incremental_price_audit.py`
- Modify: `app/services/daily_audit_store.py`
- Test: `tests/test_incremental_local_fallback.py`, `tests/test_incremental_audit_runtime.py`

**Interfaces:** a final-check result is keyed by crawl-work ID and distinguishes `REMOTE_RESULT_WON`, `SAFE_FOR_LOCAL`, `REMOTE_STILL_ACTIVE`, `SUBMIT_IDENTITY_UNCERTAIN`, and `REMOTE_CHECK_FAILED`. `claim_local_fallback()` accepts an audited terminal-failure reason only after persisted final-check proof.

- [ ] Write RED fixtures for 12:00:59 Nbdeli creation, 12:15:16 `MANUAL_REQUIRED`, and 13:00 tick; assert a supported exact failure claims without the 60-minute wait, while an identity conflict does not.
- [ ] Write RED final-check tests where remote price arrives during checking, where one sibling URL succeeds but another has no exact row, and where read-only query fails.
- [ ] Run each RED test and record the failure message.
- [ ] Separate time eligibility from proven failure eligibility. Replace job-ID membership with per-crawl typed outcome and persist exact final-check evidence before claim.
- [ ] Retain existing `complete_local_fallback()` fanout, page-price zero semantics, late-remote protection, two-attempt cap, and child budget checks.
- [ ] Run STEP1 fallback/runtime/finalize tests green.

Example assertion:

```python
assert outcome[crawl_id].status == "SAFE_FOR_LOCAL"
assert store.get_crawl_work(crawl_id)["result_json"] is not None
assert store.get_remote_job(job_id)["state"] == "MANUAL_REQUIRED"
```

### Task 3: SUBMIT_UNKNOWN Safe Handoff and Harvest-Only

**Files:**
- Modify: `app/workflows/incremental_price_audit.py`
- Modify: `app/services/daily_audit_store.py`
- Create: `app/services/submit_reconcile_policy.py`
- Test: `tests/test_incremental_local_fallback.py`, `tests/test_incremental_audit_runtime.py`, `tests/test_customer_prewarm_lifecycle.py`

**Interfaces:** conclusive exact `NOT_FOUND` increments the durable unknown-submit counter; `FOUND` restores identity; a fourth conclusive miss plus fresh final absence permits local handoff. Harvest-only may perform local fallback but never remote create/finalize.

- [ ] Write RED tests for YCW `SUBMIT_UNKNOWN`, `post_attempted=1`, no identity, 11 harvest attempts and zero conclusive misses; assert zero local calls.
- [ ] Add RED tests for `FOUND`, three conclusive `NOT_FOUND`, four conclusive `NOT_FOUND` plus a fresh absence check, and an inconclusive diagnostic/error that must not count.
- [ ] Add RED harvest-only tests: terminal failure uses bounded local fallback; no new remote POST or finalize is invoked.
- [ ] Run and capture RED failures.
- [ ] Extract the shared threshold/proof policy; persist only conclusive reconciliation results and perform a fresh read-only check before local claim.
- [ ] Call the same guarded local fallback from harvest-only after its remote sweep when budget remains; preserve existing no-remote-create/no-finalize behavior.
- [ ] Run STEP1 and prewarm lifecycle suites green.

Example assertion:

```python
assert unknown_job["recovery_attempts"] == 4
assert local_executor.calls == 1
assert remote_submit.calls == 0
```

### Task 4: Customer Prewarm Local Handoff

**Files:**
- Create: `app/services/customer_prewarm_local.py`
- Create: `scripts/customer_prewarm_local.py`
- Modify: `app/services/customer_prewarm_store.py`
- Modify: `app/services/customer_prewarm_lifecycle.py`
- Modify: `app/services/customer_prewarm_dispatch.py`
- Test: `tests/test_customer_prewarm_local.py`, `tests/test_customer_prewarm_dispatch.py`, `tests/test_customer_prewarm_lifecycle.py`

**Interfaces:** durable local job unique by `(mall_key, lookup_url)`; guarded `plan_local_prewarm()` and `run_local_prewarm_pass()` use the shared cache, per-workflow registry, pinned executor, and global lock. The existing Staples ledger remains separate.

- [ ] Write RED tests for zdet `ROUTING_BLOCKED`, Comix completed job missing one exact URL, cache-first `REMOTE_DISPATCHED`, jslink alias, unknown-submit threshold, and unsupported `SCRIPT_MISSING`.
- [ ] Write RED tests for two documents sharing one URL, concurrent claims, remote cache win before local commit, price zero rejected, risk-stop, and crashed claim not auto-replayed.
- [ ] Run RED tests and record failures.
- [ ] Add a narrow local-job table/API to the prewarm store and a bounded local runner; prioritize this route over redispatch only for supported and safely proven cases.
- [ ] Use the pinned eight-site executor for listed sites and the fixed zdet executor for zdet, both with STEP1's fixed production Python; recheck exact current cache before request and before append-only success commit.
- [ ] Run all prewarm local/dispatch/lifecycle/cache tests green.

Example assertion:

```python
assert candidate["cache_status"] == "CACHE_HIT"
assert local_executor.calls == 0  # lookup_url alias was already cached
```

### Task 5: Staples and Bounded Scheduling

**Files:**
- Modify: `app/services/staples_prewarm.py`
- Create: `scripts/run_customer_prewarm_local_scheduled.ps1`
- Create: `scripts/register_customer_prewarm_local_task.ps1`
- Test: `tests/test_staples_prewarm.py`, `tests/test_customer_prewarm_local.py`, `tests/test_customer_prewarm_dispatch_cli.py`

**Interfaces:** scheduled local runner invokes both existing Staples durable jobs and the new multi-site pass, with separate budgets and no real crawler during `--preview`/plan-only. Registration defaults to preview; applying it requires later user authorization.

- [ ] Write RED tests proving `STAPLES_PENDING` produces a durable job, invokes a fake local executor, syncs a valid cache row, and reaches `CACHE_HIT`; distinguish queued from running.
- [ ] Write RED runner tests for hard timeout, shared lock contention, E-drive temp/cache paths, and risk stop with no next-site launch.
- [ ] Run RED tests and record failures.
- [ ] Wire bounded local passes without extending the existing five-minute dispatch Scheduled Task; add preview-only registration script, but do not run its `-Apply` mode.
- [ ] Parse new PowerShell files with `Test-PowerShellFile.ps1`, then run runner/staples tests green.

Example assertion:

```python
assert summary["staples_jobs_claimed"] == 1
assert summary["staples_cache_hits"] == 1
```

### Task 6: Projections, Docs, and Verification

**Files:**
- Modify: `app/services/dashboard_projection.py`
- Modify: `app/services/prewarm_dashboard_projection.py`
- Modify: `docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md`
- Modify: `docs/runbooks/STEP_1_DASHBOARD.md`
- Modify: `TESTING.md`
- Modify: `AGENTS.md` only for the approved narrow cross-workflow automatic-prewarm rule.
- Test: `tests/test_dashboard_projection.py`, `tests/test_prewarm_dashboard_projection.py`, `tests/test_incremental_price_audit_finalize.py`

**Interfaces:** a locally closed remote job has a resolved main label but unchanged historical state/detail; prewarm reports queued/running/succeeded/failed/script-missing separately.

- [ ] Write RED projection tests for old `MANUAL_REQUIRED` and `SUBMIT_UNKNOWN` closed by local success, unresolved unknown-submit diagnostic, Staples queued without job, and `SCRIPT_MISSING`.
- [ ] Run RED tests and record failures.
- [ ] Reuse `remote_job_is_closed_by_local_fallback()` for STEP1 projection; derive prewarm labels from durable local-job state rather than `STAPLES_PENDING` alone.
- [ ] Update runbooks, `TESTING.md`, and the narrow AGENTS exception. Preserve existing complete STEP1 and STEP3 authorization boundaries.
- [ ] Run the seven user-named related suites using the actual `test_incremental_audit_runtime.py` filename plus all new suites, then a tolerable full suite; record counts and failures exactly.
- [ ] Review `git status`, `git diff --check`, sensitive strings, and production-vs-worktree identity. Deliver an audit report with `PRODUCTION_DEPLOYED=NO` and `LIVE_CRAWL_EXECUTED=NO`; propose, but do not run, a bounded live canary.

Example assertion:

```python
assert projected["state_cn"] == "本地兜底已完成"
assert projected["state"] == "MANUAL_REQUIRED"  # historical fact is retained
```
