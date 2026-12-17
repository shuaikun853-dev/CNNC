"""Contract test for the Issue #55 MODEL persistence profiling tool.

The tool (`tools/capacity_lab/persistence_profile.py`) is the repeatable evidence
generator behind `docs/audits/ISSUE55_MODEL_PERSISTENCE_20261210.md`; it must
stay runnable and must keep emitting the separately-measured sections plus the
truthful `LIVE_PROVIDER_NOT_VERIFIED` marker.  The test only runs the cheap
`micro` mode with a tiny sample count (loopback/no network for this mode).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_micro_profile_runs_and_writes_reproducible_evidence(tmp_path):
    out_dir = tmp_path / "profile"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.capacity_lab.persistence_profile",
            "--mode",
            "micro",
            "--label",
            "contract-test",
            "--out",
            str(out_dir),
            "--samples",
            "2",
            "--warmup",
            "0",
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    json_files = sorted(out_dir.glob("persistence_profile_contract-test*.json"))
    assert json_files, f"no profile JSON produced in {list(out_dir.iterdir())}"
    payload = json.loads(json_files[0].read_text(encoding="utf-8"))
    for section in ("file_primitives", "breaker", "audit", "batch_claim", "sqlite"):
        assert section in payload, section
    assert payload["kind"] == "cnnc_model_persistence_profile"
    assert payload["live_provider"] == "LIVE_PROVIDER_NOT_VERIFIED"
    assert payload["label"] == "contract-test"
    # The report explicitly separates measured facts from projections.
    assert "measurement" in payload and "not_a_projection" in payload
