"""Thin machine-readable CLI used only by the scheduled PowerShell host."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.closeout_handoff import (  # noqa: E402
    CloseoutHandoffStore,
    HandoffError,
    business_date_in_shanghai,
)


def _at(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("--at must be timezone-aware")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=(
        "register-due", "claim", "finish", "mark-exhausted", "status",
    ))
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--business-date", default="")
    parser.add_argument("--at", default="")
    parser.add_argument("--context", default="post_tick_cross")
    parser.add_argument("--authorized", action="store_true")
    parser.add_argument("--owner", default="scheduled-host")
    parser.add_argument("--lease-seconds", type=float, default=180.0)
    parser.add_argument("--lease-token", default="")
    parser.add_argument("--exit-code", type=int, default=0)
    parser.add_argument("--manual-blocked", action="store_true")
    parser.add_argument("--unknown-write", action="store_true")
    parser.add_argument("--final-attempt", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        now = _at(args.at or None)
        business_date = args.business_date or business_date_in_shanghai(now)
        store = CloseoutHandoffStore(args.runtime_root, business_date)
        if args.command == "status":
            result = store.read_view()
        elif args.command == "register-due":
            result = store.register_due(
                now=now, context=args.context, authorized=bool(args.authorized), owner=args.owner,
            )
        elif args.command == "claim":
            result = store.claim_for_closeout(
                now=now, authorized=bool(args.authorized), owner=args.owner,
                lease_seconds=args.lease_seconds,
            )
        elif args.command == "finish":
            result = store.finish_after_child(
                now=now, lease_token=args.lease_token, exit_code=args.exit_code, authorized=bool(args.authorized),
                manual_blocked=bool(args.manual_blocked), unknown_write=bool(args.unknown_write),
            )
        else:
            result = store.mark_opportunities_exhausted(
                now=now,
                authorized=bool(args.authorized),
                final_attempt=bool(args.final_attempt),
            )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0
    except (HandoffError, ValueError) as exc:
        print(json.dumps({
            "error_code": getattr(exc, "code", type(exc).__name__),
            "ok": False,
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
