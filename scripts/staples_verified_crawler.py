"""Pinned legacy navigation with independent page SKU evidence for prewarm."""
from __future__ import annotations

from copy import copy
from dataclasses import asdict, dataclass
import hashlib
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys


BASE_RELEASE_ROOT = Path(r"E:\CodexData\package-cache\crawler-releases\staples-base-8687c322")
BASE_MANIFEST_SHA256 = "c9f662314fcdd1e1f94d1ce715db5525d74df91e91b295f849ef59bb4027041e"
PROOF_FIELDS = ("page_sku_id", "sku_evidence_source", "sku_source_url", "sku_evidence_revision")
_ENTRY = "scripts/stbchina_fast_crawler.py"
_LOCAL_PACKAGES = ("crawlers", "utils")


class SourceVerificationError(RuntimeError):
    pass


def _resolve_root(root):
    path = Path(root)
    drive = PureWindowsPath(str(root)).drive.upper()
    if drive and drive != "E:":
        raise SourceVerificationError("pinned source must be on E drive")
    path = path.resolve()
    if os.name == "nt" and path.drive.upper() != "E:":
        raise SourceVerificationError("pinned source must be on E drive")
    return path


def _verify_manifest(root, expected_manifest_sha):
    root = _resolve_root(root)
    if not re.fullmatch(r"[0-9a-f]{64}", str(expected_manifest_sha)):
        raise SourceVerificationError("invalid pinned manifest trust anchor")
    manifest_path = (root / "manifest.json").resolve()
    if not manifest_path.is_relative_to(root):
        raise SourceVerificationError("pinned manifest path escaped release")
    try:
        data = manifest_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected_manifest_sha:
            raise SourceVerificationError("pinned manifest hash mismatch")
        manifest = json.loads(data.decode("utf-8"))
        if type(manifest.get("schema")) is not int or manifest["schema"] != 1:
            raise SourceVerificationError("unsupported pinned manifest schema")
        records = manifest["files"]
        if not isinstance(records, list) or not records:
            raise SourceVerificationError("empty pinned source manifest")
        files = {}
        for record in records:
            relative = record["path"]
            digest = record["sha256"]
            if (not isinstance(relative, str) or "\\" in relative or ":" in relative
                    or PurePosixPath(relative).is_absolute()
                    or any(part in {"", ".", ".."} for part in relative.split("/"))
                    or not relative.endswith(".py") or relative in files
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise SourceVerificationError("invalid pinned source record")
            source = (root / relative).resolve()
            if not source.is_relative_to(root) or not source.is_file():
                raise SourceVerificationError("pinned source missing or escaped release")
            if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
                raise SourceVerificationError("pinned source hash mismatch")
            files[relative] = digest
        inventory = {path.relative_to(root).as_posix() for path in root.rglob("*.py")}
        if inventory != set(files) or _ENTRY not in files:
            raise SourceVerificationError("pinned source inventory mismatch")
        return root, files
    except SourceVerificationError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SourceVerificationError("pinned source manifest unavailable or invalid") from exc


class _VerifiedSourceLoader(importlib.abc.Loader):
    def __init__(self, root, relative, digest):
        self.root, self.relative, self.digest = root, relative, digest

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        path = (self.root / self.relative).resolve()
        if not path.is_relative_to(self.root):
            raise SourceVerificationError("pinned import escaped release")
        try:
            source = path.read_bytes()
        except OSError as exc:
            raise SourceVerificationError("pinned import source unavailable") from exc
        if hashlib.sha256(source).hexdigest() != self.digest:
            raise SourceVerificationError("pinned import source hash mismatch")
        # Compile attested source bytes directly; cached bytecode is not trusted.
        exec(compile(source, str(path), "exec"), module.__dict__)


class _PinnedFinder(importlib.abc.MetaPathFinder):
    def __init__(self, root, files):
        self.root, self.files = root, files

    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] not in _LOCAL_PACKAGES:
            return None
        stem = fullname.replace(".", "/")
        for relative, package in ((stem + "/__init__.py", True), (stem + ".py", False)):
            if relative in self.files:
                loader = _VerifiedSourceLoader(self.root, relative, self.files[relative])
                return importlib.util.spec_from_file_location(
                    fullname, self.root / relative, loader=loader,
                    submodule_search_locations=[str((self.root / relative).parent)] if package else None,
                )
        raise SourceVerificationError("unlisted pinned package import")


def load_pinned_runner(root, expected_manifest_sha):
    root, files = _verify_manifest(root, expected_manifest_sha)
    for name, module in list(sys.modules.items()):
        if name.split(".", 1)[0] in _LOCAL_PACKAGES:
            loader = getattr(getattr(module, "__spec__", None), "loader", None)
            if (not isinstance(loader, _VerifiedSourceLoader) or loader.root != root
                    or files.get(loader.relative) != loader.digest):
                raise SourceVerificationError("cached mutable crawler module rejected")
    finder = _PinnedFinder(root, files)
    sys.meta_path.insert(0, finder)
    name = "_cnnc_staples_" + hashlib.sha256(str(root).encode()).hexdigest()[:16]
    loader = _VerifiedSourceLoader(root, _ENTRY, files[_ENTRY])
    spec = importlib.util.spec_from_file_location(name, root / _ENTRY, loader=loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        sys.meta_path.remove(finder)
        raise
    module._verify_pinned_sources = lambda: _verify_manifest(root, expected_manifest_sha)
    return module


def _complete_proof(proof, url):
    from app.services.staples_page_evidence import is_verified_staples_page_record
    return is_verified_staples_page_record(proof, submitted_url=url)


def install_page_evidence_adapter(legacy, *, collector=None, verify_sources=None):
    if getattr(legacy, "_page_evidence_adapter_installed", False):
        return legacy
    if collector is None:
        from app.services.staples_page_evidence import collect_staples_page_evidence
        collector = collect_staples_page_evidence
    result_type = getattr(legacy, "StbResult", None) or legacy.Stbchina.crawl.__globals__["StbResult"]
    original_crawler = legacy.Stbchina
    original_row = legacy.StbOutputRow
    original_build_rows = legacy.build_rows
    original_risk_window = legacy.RiskWindow

    class StrictRiskWindow(original_risk_window):
        def record(self, outcome):
            prior_stop = super().record(outcome)
            return outcome in {"403", "405", "429", "CAPTCHA", "LOGIN_REQUIRED"} or prior_stop

    @dataclass
    class VerifiedResult(result_type):
        page_sku_id: str = ""
        sku_evidence_source: str = ""
        sku_source_url: str = ""
        sku_evidence_revision: str = ""

    class VerifiedCrawler(original_crawler):
        def crawl(self, url, page=None, *, session=None):
            if verify_sources is not None:
                verify_sources()
            base = super().crawl(url, page=page, session=session)
            if not isinstance(base, result_type):
                return base
            result = VerifiedResult(**asdict(base))
            if result.status != "SUCCESS":
                return result
            if result.risk_outcome != "SUCCESS" or result.http_status != 200:
                result.status = "BLOCKED" if result.risk_outcome in {"CAPTCHA", "403", "405", "429", "LOGIN_REQUIRED"} else "PARTIAL"
                if result.risk_outcome == "SUCCESS":
                    result.risk_outcome = "PARTIAL"
                result.reason = result.reason or "PAGE_SKU_EVIDENCE_UNSAFE_CONTEXT"
                return result
            try:
                proof = collector(page, submitted_url=url, risk_state="SUCCESS")
                valid = _complete_proof(proof, url)
            except Exception:
                valid = False
            if not valid:
                result.status = result.risk_outcome = "PARTIAL"
                result.reason = "PAGE_SKU_EVIDENCE_MISSING"
                return result
            for field in PROOF_FIELDS:
                setattr(result, field, proof[field])
            return result

    @dataclass
    class VerifiedOutputRow(original_row):
        page_sku_id: str = ""
        sku_evidence_source: str = ""
        sku_source_url: str = ""
        sku_evidence_revision: str = ""

        def to_excel_row(self):
            return super().to_excel_row() + [getattr(self, field) for field in PROOF_FIELDS]

    def build_rows(urls, row_keys, state, **kwargs):
        results = dict(state.results)
        for url, key in zip(urls, row_keys, strict=True):
            event = results.get(key) or {}
            data = event.get("data") or {}
            if data.get("status") == "SUCCESS" and not _complete_proof(data, url):
                results[key] = {**event, "data": {
                    **data, "status": "PARTIAL", "risk_outcome": "PARTIAL",
                    "reason": "PAGE_SKU_EVIDENCE_MISSING",
                }}
        projected = copy(state)
        projected.results = results
        rows, diagnostics, metrics = original_build_rows(urls, row_keys, projected, **kwargs)
        for row, key in zip(rows, row_keys, strict=True):
            data = (results.get(key) or {}).get("data") or {}
            if data.get("status") == "SUCCESS" and _complete_proof(data, row.url):
                for field in PROOF_FIELDS:
                    setattr(row, field, data[field])
        return rows, diagnostics, metrics

    legacy.Stbchina = VerifiedCrawler
    legacy.RiskWindow = StrictRiskWindow
    legacy.StbOutputRow = VerifiedOutputRow
    legacy.build_rows = build_rows
    legacy.OUTPUT_HEADERS = list(legacy.OUTPUT_HEADERS) + list(PROOF_FIELDS)
    original_workbook = legacy.Workbook
    sku_column = legacy.OUTPUT_HEADERS.index("page_sku_id") + 1

    def workbook_with_text_sku(*args, **kwargs):
        book = original_workbook(*args, **kwargs)
        original_save = book.save

        def save(path):
            for cells in book.active.iter_rows(min_row=2, min_col=sku_column, max_col=sku_column):
                cells[0].number_format = "@"
            return original_save(path)

        book.save = save
        return book

    legacy.Workbook = workbook_with_text_sku
    legacy._page_evidence_adapter_installed = True
    return legacy


def main(argv=None):
    repo = Path(__file__).resolve().parents[1]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    try:
        legacy = load_pinned_runner(BASE_RELEASE_ROOT, BASE_MANIFEST_SHA256)
        install_page_evidence_adapter(legacy, verify_sources=legacy._verify_pinned_sources)
    except (SourceVerificationError, ImportError, KeyError) as exc:
        print(f"[error] verified Staples runner unavailable: {type(exc).__name__}")
        return 2
    previous = sys.argv
    if argv is not None:
        sys.argv = [str(__file__), *argv]
    try:
        return legacy.main()
    finally:
        sys.argv = previous


if __name__ == "__main__":
    raise SystemExit(main())
