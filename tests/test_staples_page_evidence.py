"""Offline tests for independently observed Staples main-product SKU evidence."""

from pathlib import Path

import pytest

from app.services.staples_page_evidence import (
    STAPLES_SKU_EVIDENCE_REVISION,
    STAPLES_SKU_EVIDENCE_SOURCE,
    collect_staples_page_evidence,
    parse_staples_page_evidence,
    staples_page_binding_matches,
)


URL = "https://www.stbchina.cn/item.html?itemId=7701954956EA"
OTHER_URL = "https://www.stbchina.cn/item.html?itemId=OTHER1"
LABEL = "\u5546\u54c1\u7f16\u7801"
FIXTURE = Path(__file__).parent / "fixtures" / "staples_product_code_20260930.html"


def expected(sku="7701954956EA", source_url=URL):
    return {
        "page_sku_id": sku,
        "sku_evidence_source": "staples-main-product-code",
        "sku_source_url": source_url,
        "sku_evidence_revision": "staples-product-code-v1",
    }


def fragment(*, sku="7701954956EA", title="Main product", label=LABEL, dd_extra="", attrs=""):
    return (
        '<div id="gdshow"><div class="main"><div class="title"><div class="title-text"><div><h1 class="ng-binding">'
        + title + '</h1></div></div></div><div class="price"><dl><dt>' + label
        + '</dt><dd ' + attrs + '>' + sku + '</dd>' + dd_extra
        + '</dl></div></div></div>'
    )


def parse(html, *, submitted_url=URL, returned_url=URL, risk_state="SUCCESS"):
    return parse_staples_page_evidence(
        html, submitted_url=submitted_url, returned_url=returned_url, risk_state=risk_state,
    )


def test_observed_sanitized_fragment_provides_independent_sku():
    assert parse(FIXTURE.read_text(encoding="utf-8")) == expected()


def test_sku_need_not_equal_url_item_id_and_source_url_is_actual_returned_url():
    returned = URL + "&source=read-only"
    assert parse(fragment(sku="00001234-A"), returned_url=returned) == expected("00001234-A", returned)


def test_public_binding_and_provenance_constants_match_collector_contract():
    assert STAPLES_SKU_EVIDENCE_SOURCE == "staples-main-product-code"
    assert STAPLES_SKU_EVIDENCE_REVISION == "staples-product-code-v1"
    assert staples_page_binding_matches(URL, URL + "&source=read-only")
    assert not staples_page_binding_matches(URL, OTHER_URL)
    assert not staples_page_binding_matches(URL, "https://evil.example/item.html?itemId=7701954956EA")


@pytest.mark.parametrize("sku", ["", "   ", "{{item.code}}", "zhpq-000001", "N/A", "null"])
def test_empty_template_and_placeholder_skus_are_rejected(sku):
    assert parse(fragment(sku=sku)) is None


@pytest.mark.parametrize("state", ["RISK_STOP", "BLOCKED", "LOGIN_REQUIRED", "CAPTCHA", "FAILED", "", None])
def test_unsuccessful_risk_state_is_rejected(state):
    assert parse(fragment(), risk_state=state) is None


@pytest.mark.parametrize("url", [
    "https://evil.example/item.html?itemId=7701954956EA",
    "https://www.stbchina.cn.evil.example/item.html?itemId=7701954956EA",
    "https://www.stbchina.cn/list.html?itemId=7701954956EA",
    "https://www.stbchina.cn/item.html",
    URL + "&itemId=OTHER1",
    "javascript:alert(1)",
])
def test_invalid_submitted_or_returned_product_url_is_rejected(url):
    assert parse(fragment(), submitted_url=url) is None
    assert parse(fragment(), returned_url=url) is None


def test_returned_product_identity_mismatch_is_rejected():
    assert parse(fragment(), returned_url=OTHER_URL) is None


@pytest.mark.parametrize("title", ["", " ", "{{item.title}}"])
def test_main_product_title_is_required(title):
    assert parse(fragment(title=title)) is None


def test_recommendation_sku_and_unvalidated_metadata_are_not_evidence():
    recommendation = '<aside><h1 class="ng-binding">Recommended</h1><div class="price"><dl><dt>' + LABEL + '</dt><dd>RECOMMEND1</dd></dl></div></aside>'
    assert parse(recommendation) is None
    assert parse('<div id="gdshow"><div class="main"><h1 class="ng-binding">Main</h1><meta data-sku="7701954956EA"></div></div>') is None
    assert parse(fragment(sku="MAIN1") + recommendation) == expected("MAIN1")


def test_nested_recommendation_title_cannot_replace_missing_main_heading():
    html = fragment().replace('<h1 class="ng-binding">Main product</h1>', '<aside><h1 class="ng-binding">Recommended</h1></aside>')
    assert parse(html) is None


def test_label_is_exact_and_dt_dd_are_not_joined_across_dl_elements():
    assert parse(fragment(label=LABEL + "X")) is None
    split = fragment().replace('</dt><dd >7701954956EA</dd>', '</dt></dl><dl><dd>7701954956EA</dd>')
    assert parse(split) is None


@pytest.mark.parametrize("extra", ['<dd>7701954956EA</dd>', '<dd>DIFFERENT1</dd>'])
def test_multiple_visible_skus_are_rejected_even_when_they_agree(extra):
    assert parse(fragment(dd_extra=extra)) is None
    second = '<dl><dt>' + LABEL + '</dt>' + extra + '</dl>'
    assert parse(fragment().replace('</div></div></div>', second + '</div></div></div>')) is None


@pytest.mark.parametrize("attrs", ['hidden', 'aria-hidden="true"', 'style="display: none"', 'style="visibility:hidden"', 'class="ng-hide"'])
def test_hidden_sku_or_hidden_main_scope_is_rejected(attrs):
    assert parse(fragment(attrs=attrs)) is None
    main = '<div class="main ng-hide">' if attrs == 'class="ng-hide"' else '<div class="main" ' + attrs + '>'
    assert parse(fragment().replace('<div class="main">', main)) is None


def test_hidden_alternative_is_ignored_and_nested_label_text_is_supported():
    html = fragment(dd_extra='<dd hidden>WRONG1</dd>').replace(LABEL, '<span>' + LABEL + '</span>')
    assert parse(html) == expected()


def test_duplicate_primary_scope_or_main_title_is_rejected():
    assert parse(fragment() + fragment()) is None
    duplicate_title = '<div class="title"><div class="title-text"><div><h1 class="ng-binding">Other</h1></div></div></div>'
    assert parse(fragment().replace('<div class="price">', duplicate_title + '<div class="price">')) is None
    assert parse(fragment().replace('</div></div></div>', '</div></div><div class="main"><h1 class="ng-binding">Other</h1></div></div>')) is None


def test_template_and_malformed_markup_are_rejected_without_scope_leakage():
    assert parse('<template>' + fragment() + '</template>') is None
    assert parse(fragment().replace('</dd>', '</dt>')) is None
    assert parse(fragment().replace('</div>', '', 1)) is None
    assert parse(fragment().replace('<h1', '<img src="unused"><h1', 1)) == expected()


class FakeElement:
    def __init__(self, text="", *, visible=True, attrs=None, children=None, semantic_hidden=False, hidden_descendant=False):
        self.text = text
        self.visible = visible
        self.attrs = dict(attrs or {})
        self.children = dict(children or {})
        self.semantic_hidden = semantic_hidden
        self.hidden_descendant = hidden_descendant

    def is_visible(self):
        return self.visible

    def get_attribute(self, name):
        return self.attrs.get(name)

    def inner_text(self):
        return self.text

    def query_selector_all(self, selector):
        return self.children.get(selector, [])

    def evaluate(self, expression):
        if "closest(" in expression:
            return self.semantic_hidden
        assert "querySelector(" in expression
        return self.hidden_descendant


class FakePage:
    def __init__(self, roots, *, url=URL, error=False):
        self.roots = roots
        self.url = url
        self.error = error
        self.queries = []

    def query_selector_all(self, selector):
        self.queries.append(selector)
        if self.error:
            raise RuntimeError("Simulated read failure")
        assert selector == "#gdshow"
        return self.roots


def fake_page(*, sku="7701954956EA", title="Main product", code_visible=True, roots=1, extra_dd=None):
    dt = FakeElement(LABEL)
    dd = FakeElement(sku, visible=code_visible)
    dl = FakeElement(children={":scope > dt": [dt], ":scope > dd": [dd] + (extra_dd or [])})
    price = FakeElement(children={":scope > dl": [dl]})
    heading = FakeElement(title)
    heading_wrapper = FakeElement(children={":scope > h1.ng-binding": [heading]})
    title_text = FakeElement(children={":scope > div": [heading_wrapper]})
    title_scope = FakeElement(children={":scope > div.title-text": [title_text]})
    main = FakeElement(children={"h1.ng-binding": [heading], ":scope > div.title": [title_scope], ":scope > .price": [price]})
    root = FakeElement(children={":scope > .main": [main]})
    return FakePage([root] * roots)


def collect(page, *, submitted_url=URL, risk_state="SUCCESS"):
    return collect_staples_page_evidence(page, submitted_url=submitted_url, risk_state=risk_state)


def test_collector_reads_only_scoped_dom_and_returns_observed_evidence():
    page = fake_page(sku="ACTUAL-PAGE-SKU")
    assert collect(page) == expected("ACTUAL-PAGE-SKU")
    assert page.queries == ["#gdshow"]


def test_collector_does_not_accept_a_nested_recommendation_heading():
    page = fake_page()
    main = page.roots[0].children[":scope > .main"][0]
    main.children["h1.ng-binding"] = [FakeElement("Recommended")]
    main.children[":scope > div.title"] = []
    assert collect(page) is None


def test_collector_rejects_computed_hidden_or_conflicting_nodes():
    assert collect(fake_page(code_visible=False)) is None
    assert collect(fake_page(extra_dd=[FakeElement("OTHER1")])) is None
    assert collect(fake_page(roots=2)) is None
    assert collect(fake_page(title="")) is None


def test_collector_stops_before_dom_reads_for_bad_risk_or_url_identity():
    page = fake_page()
    assert collect(page, risk_state="BLOCKED") is None
    assert page.queries == []
    page.url = OTHER_URL
    assert collect(page) is None
    assert page.queries == []


def test_collector_read_failure_is_fail_closed():
    assert collect(FakePage([], error=True)) is None


@pytest.mark.parametrize("level", ["root", "main", "price", "title", "label"])
def test_collector_requires_each_observed_scope_and_field_to_be_visible(level):
    page = fake_page()
    root = page.roots[0]
    main = root.children[":scope > .main"][0]
    price = main.children[":scope > .price"][0]
    title = main.children["h1.ng-binding"][0]
    label = price.children[":scope > dl"][0].children[":scope > dt"][0]
    {"root": root, "main": main, "price": price, "title": title, "label": label}[level].visible = False
    assert collect(page) is None


def test_collector_rejects_duplicate_code_dl_and_wrong_label():
    page = fake_page()
    main = page.roots[0].children[":scope > .main"][0]
    price = main.children[":scope > .price"][0]
    price.children[":scope > dl"] *= 2
    assert collect(page) is None
    page = fake_page()
    main = page.roots[0].children[":scope > .main"][0]
    main.children[":scope > .price"][0].children[":scope > dl"][0].children[":scope > dt"][0].text = LABEL + "X"
    assert collect(page) is None


def test_collector_rejects_identity_drift_during_dom_read():
    page = fake_page()
    root = page.roots[0]
    original_query = root.query_selector_all

    def changing_query(selector):
        page.url = OTHER_URL
        return original_query(selector)

    root.query_selector_all = changing_query
    assert collect(page) is None


def test_collector_inner_text_error_never_becomes_url_only_evidence():
    page = fake_page()
    main = page.roots[0].children[":scope > .main"][0]

    def failed_read():
        raise RuntimeError("Simulated text read failure")

    main.children["h1.ng-binding"][0].inner_text = failed_read
    assert collect(page) is None


def test_collector_rejects_semantically_hidden_ancestor_despite_css_visibility():
    page = fake_page()
    page.roots[0].semantic_hidden = True
    assert collect(page) is None


def test_collector_rejects_sku_from_a_hidden_descendant():
    page = fake_page()
    main = page.roots[0].children[":scope > .main"][0]
    dd = main.children[":scope > .price"][0].children[":scope > dl"][0].children[":scope > dd"][0]
    dd.hidden_descendant = True
    assert collect(page) is None


@pytest.mark.parametrize("sku", ["{{item.code}}", "zhpq-000001", ""])
def test_collector_does_not_fall_back_to_url_uid(sku):
    assert collect(fake_page(sku=sku)) is None
