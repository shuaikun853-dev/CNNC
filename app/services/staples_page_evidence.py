"""Read independent SKU evidence from the observed Staples main product scope.

The HTML parser accepts sanitized fragments, not proof of computed CSS visibility.
The live collector only reads an already-loaded page after caller risk gates pass.
Neither function navigates, queries APIs, or treats a URL itemId as SKU evidence.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
import re
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from app.services.crawl_url_identity import is_placeholder_code


STAPLES_SKU_EVIDENCE_SOURCE = "staples-main-product-code"
STAPLES_SKU_EVIDENCE_REVISION = "staples-product-code-v1"
_CODE_LABEL = "\u5546\u54c1\u7f16\u7801"
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
_IGNORED_TAGS = frozenset({"script", "style", "template", "noscript"})
_EMPTY_VALUES = frozenset({"n/a", "na", "none", "null", "undefined", "unknown", "-", "--", "\u672a\u8bc6\u522b"})


class StaplesRiskStopError(RuntimeError):
    """The verified prewarm batch stopped on access-control or risk signals."""
_HIDDEN_ANCESTOR_SCRIPT = "(node) => node.closest('[hidden], [aria-hidden=\"true\" i], .ng-hide, template, script, style, noscript') !== null"
_HIDDEN_DESCENDANT_SCRIPT = "(node) => node.querySelector('[hidden], [aria-hidden=\"true\" i], .ng-hide, template, script, style, noscript') !== null"


def _product_key(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url.strip())
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"stbchina.cn", "www.stbchina.cn"}:
            return None
        if parsed.username is not None or parsed.password is not None or parsed.path != "/item.html":
            return None
        values = parse_qs(parsed.query, keep_blank_values=True).get("itemId", [])
        if len(values) != 1 or re.fullmatch(r"[A-Za-z0-9]+", values[0]) is None:
            return None
        return values[0]
    except ValueError:
        return None


def staples_page_binding_matches(submitted_url: Any, returned_url: Any) -> bool:
    """Bind the loaded product page without deriving or comparing its real SKU."""
    submitted_key = _product_key(submitted_url)
    return submitted_key is not None and submitted_key == _product_key(returned_url)


def _hidden_attributes(attrs: dict[str, str | None]) -> bool:
    if "hidden" in attrs or str(attrs.get("aria-hidden") or "").strip().lower() == "true":
        return True
    if "ng-hide" in str(attrs.get("class") or "").split():
        return True
    declarations = {}
    for item in str(attrs.get("style") or "").split(";"):
        key, separator, value = item.partition(":")
        if separator:
            declarations[key.strip().lower()] = value.split("!", 1)[0].strip().lower()
    return declarations.get("display") == "none" or declarations.get("visibility") in {"hidden", "collapse"}


def _usable_text(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text or "{{" in text or "}}" in text:
        return None
    return text


def _sku(value: Any) -> str | None:
    text = _usable_text(value)
    if text is None or text.lower() in _EMPTY_VALUES or is_placeholder_code(text):
        return None
    return text


def is_verified_staples_page_record(record: Any, *, submitted_url: str) -> bool:
    """Validate the same page proof at journal, workbook and cache boundaries."""
    fields = ("page_sku_id", "sku_evidence_source", "sku_source_url", "sku_evidence_revision")
    return (
        isinstance(record, Mapping)
        and all(isinstance(record.get(name), str) for name in fields)
        and _sku(record["page_sku_id"]) is not None
        and record["sku_evidence_source"] == STAPLES_SKU_EVIDENCE_SOURCE
        and record["sku_evidence_revision"] == STAPLES_SKU_EVIDENCE_REVISION
        and staples_page_binding_matches(submitted_url, record["sku_source_url"])
    )


def _evidence(sku: str, returned_url: str) -> dict[str, str]:
    return {
        "page_sku_id": sku,
        "sku_evidence_source": STAPLES_SKU_EVIDENCE_SOURCE,
        "sku_source_url": returned_url,
        "sku_evidence_revision": STAPLES_SKU_EVIDENCE_REVISION,
    }


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    hidden: bool = False
    contents: list[Any] = field(default_factory=list)

    def children(self):
        return [item for item in self.contents if isinstance(item, _Node)]

    def has_class(self, name: str) -> bool:
        return name in str(self.attrs.get("class") or "").split()


class _FragmentParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("document")
        self.stack = [self.root]
        self.invalid = False

    def _add(self, tag, attrs):
        if len({key for key, _ in attrs}) != len(attrs):
            self.invalid = True
        attributes = dict(attrs)
        node = _Node(tag, attributes, self.stack[-1].hidden or tag in _IGNORED_TAGS or _hidden_attributes(attributes))
        self.stack[-1].contents.append(node)
        return node

    def handle_starttag(self, tag, attrs):
        node = self._add(tag, attrs)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self._add(tag, attrs)

    def handle_endtag(self, tag):
        if tag in _VOID_TAGS:
            return
        if len(self.stack) == 1 or self.stack[-1].tag != tag:
            self.invalid = True
            return
        self.stack.pop()

    def handle_data(self, data):
        self.stack[-1].contents.append(data)


def _walk(node):
    for child in node.children():
        yield child
        yield from _walk(child)


def _text(node):
    if node.hidden:
        return ""
    return "".join(_text(item) if isinstance(item, _Node) else item for item in node.contents)


def parse_staples_page_evidence(
    html: str, *, submitted_url: str, returned_url: str, risk_state: str,
) -> dict[str, str] | None:
    """Parse only the observed primary detail structure in an offline fragment."""
    if risk_state != "SUCCESS" or not staples_page_binding_matches(submitted_url, returned_url):
        return None
    if not isinstance(html, str):
        return None
    try:
        parser = _FragmentParser()
        parser.feed(html)
        parser.close()
        if parser.invalid or len(parser.stack) != 1:
            return None
        roots = [node for node in _walk(parser.root) if node.attrs.get("id") == "gdshow" and not node.hidden]
        if len(roots) != 1:
            return None
        mains = [node for node in roots[0].children() if node.has_class("main") and not node.hidden]
        if len(mains) != 1:
            return None
        main = mains[0]
        title = main
        for tag, class_name in (("div", "title"), ("div", "title-text"), ("div", None), ("h1", "ng-binding")):
            nodes = [node for node in title.children() if node.tag == tag and not node.hidden and (class_name is None or node.has_class(class_name))]
            if len(nodes) != 1:
                return None
            title = nodes[0]
        if _usable_text(_text(title)) is None:
            return None
        found = []
        for price in main.children():
            if not price.has_class("price") or price.hidden:
                continue
            for dl in price.children():
                if dl.tag != "dl" or dl.hidden:
                    continue
                labels = [node for node in dl.children() if node.tag == "dt" and not node.hidden and _text(node).strip() == _CODE_LABEL]
                if not labels:
                    continue
                values = [node for node in dl.children() if node.tag == "dd" and not node.hidden]
                if len(labels) != 1 or len(values) != 1:
                    return None
                value = _sku(_text(values[0]))
                if value is None:
                    return None
                found.append(value)
        return _evidence(found[0], returned_url) if len(found) == 1 else None
    except (ValueError, TypeError, RecursionError):
        return None


def _visible(element) -> bool:
    attrs = {name: value for name in ("hidden", "aria-hidden", "class", "style") if (value := element.get_attribute(name)) is not None}
    return bool(element.is_visible()) and not _hidden_attributes(attrs) and not element.evaluate(_HIDDEN_ANCESTOR_SCRIPT)


def _read_text(element) -> str | None:
    # Semantic-hidden text is not excluded by Playwright's CSS inner_text().
    if element.evaluate(_HIDDEN_DESCENDANT_SCRIPT):
        return None
    return element.inner_text()


def collect_staples_page_evidence(
    page: Any, *, submitted_url: str, risk_state: str,
) -> dict[str, str] | None:
    """Read scoped DOM handles, with computed visibility and no navigation."""
    if risk_state != "SUCCESS":
        return None
    try:
        returned_url = page.url
        if not staples_page_binding_matches(submitted_url, returned_url):
            return None
        roots = [node for node in page.query_selector_all("#gdshow") if _visible(node)]
        if len(roots) != 1:
            return None
        mains = [node for node in roots[0].query_selector_all(":scope > .main") if _visible(node)]
        if len(mains) != 1:
            return None
        main = mains[0]
        title = main
        for selector in (":scope > div.title", ":scope > div.title-text", ":scope > div", ":scope > h1.ng-binding"):
            nodes = [node for node in title.query_selector_all(selector) if _visible(node)]
            if len(nodes) != 1:
                return None
            title = nodes[0]
        if _usable_text(_read_text(title)) is None:
            return None
        found = []
        for price in main.query_selector_all(":scope > .price"):
            if not _visible(price):
                continue
            for dl in price.query_selector_all(":scope > dl"):
                if not _visible(dl):
                    continue
                labels = [node for node in dl.query_selector_all(":scope > dt") if _visible(node) and str(_read_text(node) or "").strip() == _CODE_LABEL]
                if not labels:
                    continue
                values = [node for node in dl.query_selector_all(":scope > dd") if _visible(node)]
                if len(labels) != 1 or len(values) != 1:
                    return None
                value = _sku(_read_text(values[0]))
                if value is None:
                    return None
                found.append(value)
        if len(found) != 1 or page.url != returned_url:
            return None
        return _evidence(found[0], returned_url)
    except Exception:
        return None
