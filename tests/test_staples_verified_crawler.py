from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

from scripts import staples_verified_crawler as verified


URL = "https://www.stbchina.cn/item.html?itemId=1001358701037447"
PROOF = {
    "page_sku_id": "STB-778899",
    "sku_evidence_source": "staples-main-product-code",
    "sku_source_url": URL,
    "sku_evidence_revision": "staples-product-code-v1",
}
PROOF_FIELDS = tuple(PROOF)


@pytest.fixture(autouse=True)
def isolated_imports():
    paths = list(sys.path)
    finders = list(sys.meta_path)
    names = {name for name in sys.modules if name == "crawlers" or name.startswith("crawlers.")
             or name == "utils" or name.startswith("utils.") or name.startswith("_cnnc_staples_")}
    modules = {name: sys.modules[name] for name in names}
    yield
    sys.path[:] = paths
    sys.meta_path[:] = finders
    for name in list(sys.modules):
        if name == "crawlers" or name.startswith("crawlers.") or name == "utils" or name.startswith("utils.") or name.startswith("_cnnc_staples_"):
            sys.modules.pop(name, None)
    sys.modules.update(modules)


def _manifest(root, files):
    root.mkdir(parents=True, exist_ok=True)
    records = []
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        records.append({"path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    manifest = {"schema": 1, "source_revision": "a" * 40, "files": records}
    data = json.dumps(manifest, sort_keys=True).encode()
    (root / "manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "pinned"
    expected = _manifest(root, {
        "scripts/stbchina_fast_crawler.py": "from crawlers import VALUE\n",
        "crawlers/__init__.py": "VALUE = 'verified-source'\n",
    })
    return root, expected


def test_loader_imports_only_verified_source(source):
    root, expected = source
    legacy = verified.load_pinned_runner(root, expected)
    assert legacy.VALUE == "verified-source"
    assert Path(sys.modules["crawlers"].__file__).is_relative_to(root)


@pytest.mark.parametrize("mutation", ["source", "missing", "manifest", "extra"])
def test_loader_rejects_drift_before_import(source, mutation):
    root, expected = source
    marker = root / "unexpected_import"
    if mutation == "source":
        (root / "crawlers" / "__init__.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8",
        )
    elif mutation == "missing":
        (root / "crawlers" / "__init__.py").unlink()
    elif mutation == "manifest":
        (root / "manifest.json").write_text("{}", encoding="utf-8")
    else:
        (root / "unexpected.py").write_text("raise AssertionError('unlisted')\n", encoding="utf-8")
    with pytest.raises(verified.SourceVerificationError):
        verified.load_pinned_runner(root, expected)
    assert not marker.exists()


def test_loader_rejects_manifest_path_traversal(tmp_path):
    root = tmp_path / "pinned"
    root.mkdir()
    data = json.dumps({"schema": 1, "files": [{"path": "../escape.py", "sha256": "a" * 64}]}).encode()
    (root / "manifest.json").write_bytes(data)
    with pytest.raises(verified.SourceVerificationError):
        verified.load_pinned_runner(root, hashlib.sha256(data).hexdigest())


def test_loader_rejects_c_drive_without_creating_files():
    with pytest.raises(verified.SourceVerificationError):
        verified.load_pinned_runner(Path("C:/not-a-runner"), "a" * 64)


def test_loader_rejects_cached_mutable_module(source, monkeypatch, tmp_path):
    root, expected = source
    monkeypatch.setitem(sys.modules, "crawlers", SimpleNamespace(__file__=str(tmp_path / "mutable.py")))
    with pytest.raises(verified.SourceVerificationError):
        verified.load_pinned_runner(root, expected)


@dataclass
class FakeResult:
    url: str
    uid: str
    title: str = "test product"
    price: float | None = 19.50
    status: str = "SUCCESS"
    risk_outcome: str = "SUCCESS"
    http_status: int | None = 200
    reason: str = ""


@dataclass
class FakeOutputRow:
    title: str = ""
    uid: str = ""
    url: str = ""
    price: object = ""
    comment_count: object = None
    status: str = ""
    fail_reason: str = ""
    crawl_time: str = ""
    elapsed_s: float = 0.0

    def to_excel_row(self):
        return [self.title, self.uid, self.url, self.price, self.comment_count,
                self.status, self.fail_reason, self.crawl_time, self.elapsed_s]


def _legacy(result):
    class FakeCrawler:
        def crawl(self, url, page=None, *, session=None):
            page.goto(url)
            return replace(result, url=url)

    class FakeRiskWindow:
        def __init__(self, outcomes=()):
            self._outcomes = list(outcomes)

        @property
        def outcomes(self):
            return tuple(self._outcomes)

        def record(self, outcome):
            self._outcomes.append(outcome)
            return outcome in {"429", "CAPTCHA", "LOGIN_REQUIRED"}

    module = SimpleNamespace(
        Stbchina=FakeCrawler, StbResult=FakeResult, StbOutputRow=FakeOutputRow,
        RiskWindow=FakeRiskWindow,
        OUTPUT_HEADERS=["title", "uid", "url", "price", "comment", "status", "reason", "time", "elapsed"],
        Workbook=openpyxl.Workbook,
    )

    def build_rows(urls, keys, state, **_kwargs):
        rows = []
        for url, key in zip(urls, keys, strict=True):
            data = state.results[key]["data"]
            rows.append(module.StbOutputRow(
                title=data["title"], uid=data["uid"], url=url, price=data["price"],
                status="SUCCESS" if data["status"] == "SUCCESS" else "FAILED",
            ))
        return rows, [{"outcome": state.results[key]["data"]["status"]} for key in keys], {}

    module.build_rows = build_rows
    def save_output(rows, path):
        book = module.Workbook()
        book.active.append(module.OUTPUT_HEADERS)
        for row in rows:
            book.active.append(row.to_excel_row())
        book.save(path)
    module.save_output = save_output
    return module


class FakePage:
    def __init__(self):
        self.navigations = []

    def goto(self, url):
        self.navigations.append(url)


def _adapted(result, *, proof=PROOF, verify_sources=None):
    legacy = _legacy(result)
    calls = []

    def collect(page, *, submitted_url, risk_state):
        calls.append((page, submitted_url, risk_state))
        return proof

    verified.install_page_evidence_adapter(legacy, collector=collect, verify_sources=verify_sources)
    return legacy, calls


def test_adapter_reuses_one_navigation_and_keeps_url_uid():
    legacy, calls = _adapted(FakeResult(URL, "1001358701037447"))
    page = FakePage()
    result = legacy.Stbchina().crawl(URL, page=page, session=object())
    assert page.navigations == [URL]
    assert calls == [(page, URL, "SUCCESS")]
    assert result.status == result.risk_outcome == "SUCCESS"
    assert result.uid == "1001358701037447"
    assert {field: asdict(result)[field] for field in PROOF_FIELDS} == PROOF


@pytest.mark.parametrize("status,risk,http", [
    ("BLOCKED", "403", 403), ("LOGIN_REQUIRED", "LOGIN_REQUIRED", 401),
    ("FAILED", "TIMEOUT", None), ("PARTIAL", "PARTIAL", 200),
    ("SUCCESS", "SUCCESS", 302), ("SUCCESS", "CAPTCHA", 200),
])
def test_adapter_does_not_collect_on_failed_or_risk_page(status, risk, http):
    base = FakeResult(URL, "url-id", status=status, risk_outcome=risk, http_status=http)
    legacy, calls = _adapted(base)
    page = FakePage()
    result = legacy.Stbchina().crawl(URL, page=page, session=object())
    assert calls == [] and page.navigations == [URL]
    assert result.status != "SUCCESS" or (risk == "SUCCESS" and http == 200)
    if status != "SUCCESS":
        assert result.status == status and result.risk_outcome == risk


@pytest.mark.parametrize("proof", [None, {}, {"page_sku_id": "url-id"}])
def test_url_only_success_is_downgraded_without_another_navigation(proof):
    legacy, _ = _adapted(FakeResult(URL, "1001358701037447"), proof=proof)
    page = FakePage()
    result = legacy.Stbchina().crawl(URL, page=page, session=object())
    assert result.status == result.risk_outcome == "PARTIAL"
    assert result.reason == "PAGE_SKU_EVIDENCE_MISSING"
    assert result.uid == "1001358701037447" and page.navigations == [URL]


def test_source_drift_preflight_stops_before_super_navigation():
    def reject():
        raise verified.SourceVerificationError("source drift")
    legacy, calls = _adapted(FakeResult(URL, "url-id"), verify_sources=reject)
    page = FakePage()
    with pytest.raises(verified.SourceVerificationError):
        legacy.Stbchina().crawl(URL, page=page, session=object())
    assert calls == [] and page.navigations == []


def test_proof_survives_journal_and_appended_excel_columns(tmp_path):
    legacy, _ = _adapted(FakeResult(URL, "1001358701037447"))
    result = legacy.Stbchina().crawl(URL, page=FakePage(), session=object())
    journal = tmp_path / "fake_journal.json"
    journal.write_text(json.dumps({"key": {"data": asdict(result)}}), encoding="utf-8")
    state = SimpleNamespace(results=json.loads(journal.read_text(encoding="utf-8")))
    rows, _, _ = legacy.build_rows([URL], ["key"], state)
    assert legacy.OUTPUT_HEADERS[-4:] == list(PROOF_FIELDS)
    assert rows[0].to_excel_row()[:9] == ["test product", "1001358701037447", URL, 19.5, None, "SUCCESS", "", "", 0.0]
    assert rows[0].to_excel_row()[-4:] == list(PROOF.values())
    workbook = openpyxl.Workbook()
    workbook.active.append(legacy.OUTPUT_HEADERS)
    workbook.active.append(rows[0].to_excel_row())
    path = tmp_path / "result.xlsx"
    workbook.save(path)
    readback = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        assert list(readback.active.iter_rows(min_row=2, values_only=True))[0][-4:] == tuple(PROOF.values())
    finally:
        readback.close()


def test_old_url_only_success_journal_is_not_projected_as_success():
    legacy, calls = _adapted(FakeResult(URL, "1001358701037447"))
    original_data = asdict(FakeResult(URL, "1001358701037447"))
    state = SimpleNamespace(results={"key": {"data": original_data}})

    rows, diagnostics, _ = legacy.build_rows([URL], ["key"], state)

    assert rows[0].status == "FAILED" and diagnostics[0]["outcome"] == "PARTIAL"
    assert rows[0].to_excel_row()[-4:] == ["", "", "", ""]
    assert original_data["status"] == "SUCCESS" and calls == []


def test_collector_exception_is_partial_without_revisit():
    legacy = _legacy(FakeResult(URL, "url-id"))
    def unavailable(*_args, **_kwargs):
        raise ValueError("page read failed")
    verified.install_page_evidence_adapter(legacy, collector=unavailable)
    page = FakePage()
    result = legacy.Stbchina().crawl(URL, page=page, session=object())
    assert result.status == result.risk_outcome == "PARTIAL"
    assert page.navigations == [URL]


def test_verified_sources_are_rechecked_after_initial_import(source):
    root, expected = source
    legacy = verified.load_pinned_runner(root, expected)
    (root / "crawlers" / "__init__.py").write_text("VALUE='drifted'\n", encoding="utf-8")
    with pytest.raises(verified.SourceVerificationError):
        legacy._verify_pinned_sources()


@pytest.mark.parametrize("sku", ["", "--", "UNKNOWN", "N/A", "{{product.code}}", "zhpq-placeholder"])
def test_placeholder_proof_is_neither_live_nor_resumed_success(sku):
    proof = {**PROOF, "page_sku_id": sku}
    legacy, _ = _adapted(FakeResult(URL, "url-id"), proof=proof)
    result = legacy.Stbchina().crawl(URL, page=FakePage(), session=object())
    assert result.status == result.risk_outcome == "PARTIAL"
    data = {**asdict(FakeResult(URL, "url-id")), **proof}
    rows, diagnostics, _ = legacy.build_rows([URL], ["key"], SimpleNamespace(results={"key": {"data": data}}))
    assert rows[0].status == "FAILED" and diagnostics[0]["outcome"] == "PARTIAL"
    assert data["status"] == "SUCCESS"


def test_original_writer_saves_long_page_sku_as_text_with_text_format(tmp_path):
    sku = "717139612794245120123456"
    proof = {**PROOF, "page_sku_id": sku}
    legacy, _ = _adapted(FakeResult(URL, "url-id"), proof=proof)
    result = legacy.Stbchina().crawl(URL, page=FakePage(), session=object())
    state = SimpleNamespace(results={"key": {"data": asdict(result)}})
    rows, _, _ = legacy.build_rows([URL], ["key"], state)
    legacy.OUTPUT_HEADERS[:9] = [
        "\u5546\u54c1\u6807\u9898", "uid", "\u5546\u54c1\u94fe\u63a5",
        "\u5546\u54c1\u4ef7\u683c", "\u8bc4\u8bba\u6570", "\u91c7\u96c6\u72b6\u6001",
        "\u5931\u8d25\u539f\u56e0", "\u91c7\u96c6\u65f6\u95f4", "\u8017\u65f6\u79d2",
    ]
    rows[0].status = "\u6210\u529f"
    output = tmp_path / "text_sku.xlsx"
    legacy.save_output(rows, output)
    workbook = openpyxl.load_workbook(output, read_only=True, data_only=True)
    try:
        cell = workbook.active.cell(2, 10)
        assert cell.value == sku and cell.data_type == "s"
        assert cell.number_format == "@"
    finally:
        workbook.close()
    from scripts.monitor_stb_fallback import read_stbchina_results
    record = read_stbchina_results(output)[URL]
    assert {field: record[field] for field in PROOF_FIELDS} == proof
    assert record["uid"] == "url-id"


@pytest.mark.parametrize("outcome,stop", [
    ("403", True), ("405", True), ("429", True), ("CAPTCHA", True), ("LOGIN_REQUIRED", True),
    ("TIMEOUT", False), ("NETWORK_ERROR", False), ("503", False),
])
def test_verified_risk_window_stops_on_first_access_restriction_preserving_history(outcome, stop):
    legacy, _ = _adapted(FakeResult(URL, "url-id"))
    window = legacy.RiskWindow(("TIMEOUT",))
    assert window.record(outcome) is stop
    assert window.outcomes == ("TIMEOUT", outcome)
