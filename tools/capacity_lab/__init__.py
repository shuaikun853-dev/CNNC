"""Offline end-to-end capacity lab for the CNNC STEP_1 incremental pipeline.

This package is NEW code (WP10). It never touches the network, the production
runtime, the production database, or product code. It drives the *real* durable
tick engine (``app.workflows.incremental_price_audit.run_incremental_tick``)
against six scripted external-boundary doubles and a virtual clock, so the
1k/6k/10k/12k capacity suite runs in seconds while still exercising the real
SQLite state machine, budgets, recovery and idempotency contracts.

Modules:
    clock       - thread-safe virtual clock (parallel-aware)
    shape       - production-shape SaaS/customer row generator
    doubles     - six boundary doubles + fake SaaS/customer wire transport
    metrics     - unified metrics collector (virtual + real measurements)
    lab         - the capacity runner (sizes 1k/6k/10k/12k)
    scenarios   - 18 fault-injection scenarios with explicit invariants
    run_capacity- single CLI driver

Only the documented seam ``TickDependencies`` and public engine/store APIs are
used. No product file is imported for its private internals.
"""

__all__ = [
    "clock",
    "shape",
    "doubles",
    "metrics",
    "lab",
    "scenarios",
]
