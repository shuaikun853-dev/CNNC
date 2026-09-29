from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys

import pytest

from app.services.daily_audit_store import LeaseUnavailable


@pytest.mark.parametrize(
    "mall,url",
    [
        ("nbdeli", "https://b2b.nbdeli.com/item/1"),
        ("guangbo", "https://btob.guangbo.net/item/1"),
        ("ofs", "https://www.officemate.cn/item/1"),
        ("lxwlmall", "https://www.lxwlmall.com/item/1"),
        ("qstbg", "https://www.qstbg.com/item/1"),
        ("ycw", "https://www.ycw.cn/item/1"),
        ("comix", "https://www.qx.com/item/1"),
        ("tima", "https://www.tima365.com/item/1"),
    ],
)
def test_fixed_step1_capability_has_exact_host(mall, url):
    from app.services.local_crawler_capability import capability_for_url
    capability = capability_for_url(mall, url, "step1")
    assert capability is not None
    assert capability.executor_kind == "multisite"
    assert capability_for_url(mall, "https://evil.example/item/1", "step1") is None


def test_zdet_is_prewarm_only_and_staples_has_separate_executor():
    from app.services.local_crawler_capability import capability_for_url
    zdet = "https://b.zdet.net/mall/item?id=123"
    assert capability_for_url("zdet", zdet, "step1") is None
    assert capability_for_url("zdet", zdet, "prewarm").executor_kind == "zdet"
    assert capability_for_url("stbchina", "https://www.stbchina.cn/item/1", "prewarm").executor_kind == "staples"


def test_global_lock_identity_is_stable_across_callers(tmp_path: Path):
    from app.services.global_crawler_lock import global_crawler_lock
    first = global_crawler_lock(tmp_path)
    second = global_crawler_lock(tmp_path)
    assert first.identity == second.identity
    with first:
        with pytest.raises(LeaseUnavailable):
            second.acquire()


def test_global_lock_blocks_independent_process(tmp_path: Path):
    from app.services.global_crawler_lock import global_crawler_lock

    child = (
        "import sys; "
        "from app.services.global_crawler_lock import global_crawler_lock; "
        "from app.services.daily_audit_store import LeaseUnavailable; "
        "lock=global_crawler_lock(sys.argv[1]); "
        "\ntry:\n lock.acquire()\nexcept LeaseUnavailable:\n sys.exit(7)"
        "\nelse:\n lock.release(); sys.exit(0)"
    )
    with global_crawler_lock(tmp_path):
        result = subprocess.run(
            [sys.executable, "-c", child, str(tmp_path)],
            cwd=Path(__file__).resolve().parents[1],
            env=os.environ.copy(), capture_output=True, text=True, timeout=15,
            check=False,
        )
    assert result.returncode == 7, result.stderr
