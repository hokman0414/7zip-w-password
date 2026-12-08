from datetime import date

from silent_stocks.assignments import insider_cluster
from silent_stocks.context import SliceView
from silent_stocks.insider import cluster, parse_form4
from silent_stocks.models import Vote

from .conftest import make_ctx

BUY = """
<ownershipDocument>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Ann Lee</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><officerTitle>CEO</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-10-01</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>10</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-09-01</value></transactionDate>
      <transactionCoding><transactionCode>A</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>5000</value></transactionShares>
        <transactionPricePerShare><value>0</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>
"""

PLAN = """
<ownershipDocument>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Bob Chen</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><officerTitle>CFO</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-10-02</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>2000</value></transactionShares>
        <transactionPricePerShare><value>12</value></transactionPricePerShare>
      </transactionAmounts>
      <footnoteId id="F1"/>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
  <footnotes><footnote id="F1">Effected pursuant to a Rule 10b5-1 plan.</footnote></footnotes>
</ownershipDocument>
"""


def _trade(owner, code, shares, price, day="2026-10-01"):
    traded = date.fromisoformat(day)
    return {"owner": owner, "title": "CEO", "code": code, "shares": shares, "price": price,
            "traded": traded, "filed": traded, "url": f"https://www.sec.gov/Archives/{owner}"}


def test_parser_keeps_open_market_buys_and_drops_grants_and_plans():
    buys = parse_form4(BUY, "https://www.sec.gov/a.xml", date(2026, 10, 3))
    assert len(buys) == 1 and buys[0]["code"] == "P" and buys[0]["owner"] == "Ann Lee"
    assert parse_form4(PLAN, "https://www.sec.gov/b.xml", date(2026, 10, 3)) == []
    assert parse_form4("<html>not a filing</html>", "https://www.sec.gov/c", date(2026, 10, 3)) == []


def test_cluster_needs_two_owners():
    as_of = date(2026, 11, 6)
    one = cluster([_trade("Ann", "P", 100, 10)], as_of)
    assert len(one["buyers"]) == 1
    two = cluster([_trade("Ann", "P", 100, 10), _trade("Bob", "P", 50, 8, "2026-10-02")], as_of)
    assert two["buyers"] == {"Ann", "Bob"} and two["buy_usd"] == 1400


def test_assignment_votes_from_public_filings():
    ctx = make_ctx()
    view = SliceView(ctx, ("filings",))
    assert insider_cluster(view).vote == Vote.UNKNOWN

    ctx.insider_loaded = True
    assert "No open-market" in insider_cluster(view).finding

    ctx.insider_trades = [_trade("Ann", "P", 100, 10), _trade("Bob", "P", 50, 8, "2026-10-02")]
    yes = insider_cluster(view)
    assert yes.vote == Vote.YES and yes.support

    ctx.insider_trades = [_trade("Ann", "S", 100, 20), _trade("Bob", "S", 100, 20, "2026-10-02")]
    no = insider_cluster(view)
    assert no.vote == Vote.NO and no.contra
