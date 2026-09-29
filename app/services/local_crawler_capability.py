"""Fixed, workflow-scoped local crawler capability registry."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class LocalCrawlerCapability:
    mall_key: str
    site_code: str
    hosts: frozenset[str]
    executor_kind: str
    step1_enabled: bool
    prewarm_enabled: bool


_CAPABILITIES = (
    LocalCrawlerCapability("nbdeli", "nbdeli", frozenset({"b2b.nbdeli.com"}), "multisite", True, True),
    LocalCrawlerCapability("guangbo", "guangbo", frozenset({"btob.guangbo.net"}), "multisite", True, True),
    LocalCrawlerCapability("ofs", "officemate", frozenset({"officemate.cn", "www.officemate.cn"}), "multisite", True, True),
    LocalCrawlerCapability("lxwlmall", "lxwlmall", frozenset({"www.lxwlmall.com"}), "multisite", True, True),
    LocalCrawlerCapability("qstbg", "qstbg", frozenset({"qstbg.com", "www.qstbg.com"}), "multisite", True, True),
    LocalCrawlerCapability("ycw", "ycw", frozenset({"ycw.cn", "www.ycw.cn"}), "multisite", True, True),
    LocalCrawlerCapability("comix", "comix", frozenset({"qx.com", "www.qx.com", "comix.com.cn", "www.comix.com.cn"}), "multisite", True, True),
    LocalCrawlerCapability("tima", "tima", frozenset({"tima365.com", "www.tima365.com"}), "multisite", True, True),
    LocalCrawlerCapability("zdet", "zdet", frozenset({"b.zdet.net"}), "zdet", False, True),
    LocalCrawlerCapability("stbchina", "stbchina", frozenset({"stbchina.cn", "www.stbchina.cn"}), "staples", False, True),
)


def capability_for_url(mall_key: str, url: str, workflow: str) -> LocalCrawlerCapability | None:
    """Return only explicitly enabled capabilities for an exact HTTPS host."""
    parsed = urlparse(str(url))
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    for capability in _CAPABILITIES:
        if (mall_key and capability.mall_key != mall_key) or parsed.hostname.lower() not in capability.hosts:
            continue
        if workflow == "step1" and capability.step1_enabled:
            return capability
        if workflow == "prewarm" and capability.prewarm_enabled:
            return capability
    return None
