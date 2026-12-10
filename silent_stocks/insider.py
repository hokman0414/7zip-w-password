"""Public Form 4 open-market trades.

Officers, directors, and 10% holders file these with the SEC. Grants, gifts, and
option exercises are ignored. A sale footnoted as a Rule 10b5-1 plan is ignored.
The pattern is a cluster: two or more reporting owners on the same side.
"""
from __future__ import annotations

from datetime import date
from xml.etree import ElementTree

OPEN_MARKET = {"P", "S"}
WINDOW_DAYS = 180
MAX_FILINGS = 6


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(node: ElementTree.Element, name: str) -> str:
    for child in node.iter():
        if _local(child.tag) == name:
            value = (child.text or "").strip()
            if value:
                return value
            for nested in child:
                if (nested.text or "").strip():
                    return nested.text.strip()
    return ""


def _num(node: ElementTree.Element, name: str) -> float | None:
    raw = _text(node, name).replace(",", "")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _footnotes(root: ElementTree.Element) -> dict[str, str]:
    out = {}
    for node in root.iter():
        if _local(node.tag) != "footnote":
            continue
        fid = node.attrib.get("id") or ""
        out[fid] = " ".join(node.itertext()).strip()
    return out


def _planned(node: ElementTree.Element, notes: dict[str, str]) -> bool:
    blob = " ".join(node.itertext())
    for child in node.iter():
        if _local(child.tag) == "footnoteId":
            blob += " " + notes.get(child.attrib.get("id", ""), "")
    low = blob.lower()
    return "10b5-1" in low or "10b5" in low


def parse_form4(xml_text: str, source_url: str, filed: date) -> list[dict]:
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return []
    if _local(root.tag) != "ownershipDocument":
        found = next((n for n in root.iter() if _local(n.tag) == "ownershipDocument"), None)
        if found is None:
            return []
        root = found
    owner = _text(root, "rptOwnerName") or "reporting owner"
    title = _text(root, "officerTitle")
    notes = _footnotes(root)
    rows = []
    for node in root.iter():
        if _local(node.tag) != "nonDerivativeTransaction":
            continue
        code = _text(node, "transactionCode").upper()
        if code not in OPEN_MARKET or _planned(node, notes):
            continue
        traded = _text(node, "transactionDate")
        try:
            traded_on = date.fromisoformat(traded[:10])
        except ValueError:
            traded_on = filed
        shares = _num(node, "transactionShares")
        price = _num(node, "transactionPricePerShare")
        if shares is None or shares <= 0:
            continue
        rows.append({
            "owner": owner,
            "title": title,
            "code": code,
            "shares": shares,
            "price": price or 0.0,
            "traded": traded_on,
            "filed": filed,
            "url": source_url,
        })
    return rows


def cluster(trades: list[dict], as_of: date) -> dict:
    window = [t for t in trades if 0 <= (as_of - t["traded"]).days <= WINDOW_DAYS]
    buys = [t for t in window if t["code"] == "P"]
    sells = [t for t in window if t["code"] == "S"]
    buyers = {t["owner"] for t in buys}
    sellers = {t["owner"] for t in sells}
    buy_usd = sum(t["shares"] * t["price"] for t in buys)
    sell_usd = sum(t["shares"] * t["price"] for t in sells)
    return {"buyers": buyers, "sellers": sellers, "buy_usd": buy_usd, "sell_usd": sell_usd, "buys": buys, "sells": sells}


def load_open_market(sec, cik: int, as_of: date, filings: list[dict]) -> list[dict]:
    rows: list[dict] = []
    taken = 0
    for filing in filings:
        if filing.get("form") not in {"4", "4/A"}:
            continue
        filed = filing.get("filed")
        if not isinstance(filed, date) or (as_of - filed).days > WINDOW_DAYS:
            continue
        if taken >= MAX_FILINGS:
            break
        taken += 1
        url = filing.get("url") or ""
        if not url:
            continue
        try:
            text, _ = sec.http.get_text(url, ttl_hours=24 * 7)
        except Exception:  # noqa: BLE001 - one unreadable filing does not abort the company
            continue
        rows.extend(parse_form4(text, url, filed))
    return rows
