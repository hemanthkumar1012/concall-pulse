"""Small, tolerant XBRL reader for announcement metadata (symbol, scrip code, ISIN, event type, dates).

Element names differ between the exchange taxonomies, so leaf elements are mapped by
name pattern instead of a fixed schema. Entities and network access are off (no XXE).
"""

from __future__ import annotations

import re
from typing import Any

from lxml import etree

_URL = re.compile(r"https?://[^\s\"'<>]+", re.I)

# local-name pattern -> normalised field (first match wins, order matters)
_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(nse)?symbol(ofcompany|ofthecompany)?$"), "nse_symbol"),
    (re.compile(r"scripcode|securitycode"), "scrip_code"),
    (re.compile(r"^isin(code|number|ofcompany)?$"), "isin"),
    (re.compile(r"nameofthecompany|nameofcompany|companyname|nameoflistedentity|nameoftheentity"), "company"),
    (re.compile(r"dateofoccurrence|dateofevent|dateofthemeet|dateofmeet|dateofcall|dateofanalyst"), "event_date"),
    (re.compile(r"dateofreport|dateofsubmission|dateofintimation"), "report_date"),
    (re.compile(r"typeofevent|eventtype|typeofannouncement|categoryofannouncement|natureofevent|typeofmeet"), "event_type"),
    (re.compile(r"^subject|headline"), "subject"),
    (re.compile(r"quarter|periodofreport|financialperiod"), "period"),
]


def _local(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def parse_xbrl(data: bytes) -> dict[str, Any]:
    """Return {"fields": {localName: value}, "normalized": {...}, "urls": [...]}."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True, huge_tree=False)
    try:
        root = etree.fromstring(data, parser=parser)
    except (etree.XMLSyntaxError, ValueError):
        root = None
    fields: dict[str, str] = {}
    urls: list[str] = []
    if root is not None:
        for el in root.iter():
            name = _local(el.tag)
            if not name or len(el):
                continue
            text = (el.text or "").strip()
            if not text:
                continue
            fields.setdefault(name, text)
            urls.extend(_URL.findall(text))
    normalized: dict[str, str] = {}
    for name, value in fields.items():
        lname = name.lower()
        for pattern, target in _RULES:
            if target in normalized:
                continue
            if pattern.search(lname):
                normalized[target] = value
                break
    pdfs = [u for u in urls if u.lower().split("?")[0].endswith(".pdf")]
    return {"fields": fields, "normalized": normalized, "urls": urls, "pdf_urls": pdfs}
