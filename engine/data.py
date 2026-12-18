"""Free data: SEC EDGAR (financials) + Yahoo Finance / Stooq (price). No account or key.

SEC asks every visitor to identify themselves with a contact email in the
request header — that's the only thing you need to provide.

ROIC is computed from the raw 10-K filings:
    NOPAT = operating income x (1 - income tax / pretax income)
    Invested capital = total debt + shareholders' equity     (year-end)
    ROIC = NOPAT / invested capital
Cash is NOT subtracted from invested capital, so cash-rich companies aren't
flattered (e.g. Veeva comes out ~10%, close to roic.ai's own figure).
When equity is so negative that invested capital <= 0 (heavy buybacks),
the year is left blank and flagged for manual review.
"""
from __future__ import annotations

import io
import json
import time
import urllib.request
from datetime import date

from .analysis import Inputs

SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

# First concept found wins. Order = preference.
CONCEPTS = {
    "ocf": ["NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment",
              "PaymentsToAcquireProductiveAssets",
              "PaymentsForCapitalImprovements",
              "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
              "PaymentsToAcquireOtherPropertyPlantAndEquipment",
              "PaymentsForProceedsFromProductiveAssets"],
    "ebit": ["OperatingIncomeLoss"],
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                "SalesRevenueGoodsNet", "SalesRevenueServicesNet", "RevenuesNetOfInterestExpense"],
    "pretax": ["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
               "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
               "IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic"],
    "tax": ["IncomeTaxExpenseBenefit"],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "interest": ["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt"],
    "equity": ["StockholdersEquity",
               "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
               "PartnersCapital",                      # MLPs (e.g. EPD)
               "PartnersCapitalIncludingPortionAttributableToNoncontrollingInterest",
               "MembersEquity"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", "Cash"],
    "st_inv": ["ShortTermInvestments", "MarketableSecuritiesCurrent",
               "AvailableForSaleSecuritiesDebtSecuritiesCurrent", "OtherShortTermInvestments"],
    "debt_total": ["LongTermDebt", "DebtLongtermAndShorttermCombinedAmount"],
    "debt_noncurrent": ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations",
                        "LongTermDebtAndFinanceLeaseLiabilitiesNoncurrent", "LongTermNotesPayable",
                        "SeniorLongTermNotes", "ConvertibleNotesPayableNoncurrent"],
    "debt_current": ["LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent",
                     "ConvertibleNotesPayableCurrent"],
    "debt_current_all": ["DebtCurrent"],
    "st_borrow": ["ShortTermBorrowings", "CommercialPaper"],
    "shares_diluted": ["WeightedAverageNumberOfDilutedSharesOutstanding",
                       "WeightedAverageLimitedPartnershipUnitsOutstandingDiluted",
                       "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
                       "WeightedAverageLimitedPartnershipUnitsOutstanding"],
}
DURATION = {"ocf", "capex", "ebit", "revenue", "pretax", "tax", "net_income", "interest", "shares_diluted"}


# ---- HTTP ------------------------------------------------------------------
def _get(url: str, contact: str, timeout=30) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": f"MoatScreener/2.0 {contact}", "Accept-Encoding": "identity"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise RuntimeError("unreachable")


class SecClient:
    """Thin SEC client. Respects SEC's 10 requests/second limit."""
    def __init__(self, contact: str, getter=_get):
        if "@" not in (contact or ""):
            raise ValueError("SEC requires a contact email")
        self.contact, self._get, self._last = contact, getter, 0.0
        self._tickers = None

    def _fetch_json(self, url):
        wait = 0.12 - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        return json.loads(self._get(url, self.contact))

    def lookup(self, ticker: str):
        if self._tickers is None:
            raw = self._fetch_json(SEC_TICKERS)
            self._tickers = {v["ticker"].upper(): (int(v["cik_str"]), v["title"]) for v in raw.values()}
        t = ticker.upper().split(":")[-1].replace(".", "-")
        if t not in self._tickers:
            raise LookupError(f"'{ticker}' isn't an SEC-registered US filer")
        return self._tickers[t]

    def facts(self, cik: int):
        return self._fetch_json(SEC_FACTS.format(cik=cik))


# ---- parsing SEC XBRL facts --------------------------------------------------
def _d(s):
    return date.fromisoformat(s)


def _annual_series(facts: dict, concept: str, duration: bool) -> dict[date, float]:
    """{period end date: value} from 10-K filings; latest filing wins for restatements."""
    node = facts.get("facts", {}).get("us-gaap", {}).get(concept)
    if not node:
        return {}
    unit = "shares" if concept.startswith("WeightedAverage") else "USD"
    out, filed = {}, {}
    for f in node.get("units", {}).get(unit, []):
        if not str(f.get("form", "")).startswith("10-K"):
            continue
        if duration:
            if "start" not in f:
                continue
            days = (_d(f["end"]) - _d(f["start"])).days
            if not 350 <= days <= 380:
                continue
        end = _d(f["end"])
        if end not in filed or f.get("filed", "") >= filed[end]:
            out[end], filed[end] = float(f["val"]), f.get("filed", "")
    return out


def _pick_max(facts, key):
    """For revenue: companies tag both a total and sub-totals; the largest figure
    for a period is the total, which also stays consistent across tag switches."""
    out = {}
    for c in CONCEPTS[key]:
        for d, v in _annual_series(facts, c, True).items():
            m = next((m for m in out if abs((d - m).days) <= 10), None)
            if m is None:
                out[d] = v
            elif v > out[m]:
                out[m] = v
    return out


def _pick(facts, key):
    """Merge all candidate concepts: companies often switch tags between years,
    so for each period use the most-preferred concept that has a value."""
    merged = {}
    for c in CONCEPTS[key]:
        for d, v in _annual_series(facts, c, key in DURATION).items():
            if not any(abs((d - m).days) <= 10 for m in merged):
                merged[d] = v
    return merged


def _near(series: dict[date, float], target: date, tol=10):
    best = None
    for d, v in series.items():
        if abs((d - target).days) <= tol and (best is None or abs((d - target).days) < best[0]):
            best = (abs((d - target).days), v)
    return None if best is None else best[1]


def _cover_shares(facts: dict):
    """Shares outstanding from the most recent 10-K/10-Q cover page (dei).
    Multi-class companies report one row per class on the same date, so sum them."""
    node = facts.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding")
    if not node:
        return None
    rows = [f for f in node.get("units", {}).get("shares", []) if f.get("val")]
    if not rows:
        return None
    latest = max(rows, key=lambda f: (f.get("filed", ""), f.get("end", "")))
    same = [f for f in rows if f.get("accn") == latest.get("accn") and f.get("end") == latest.get("end")]
    return float(sum({f["val"] for f in same})) or None


SPLIT_RATIOS = (2, 3, 4, 5, 8, 10, 15, 20, 25, 30, 40, 50)


def _split_ratio(shares, cover):
    """If cover-page count / diluted count looks like a clean stock split, return it."""
    if not shares or not cover:
        return None
    r = cover / shares
    for k in SPLIT_RATIOS:
        for target in (k, 1 / k):
            if abs(r / target - 1) <= 0.08:
                return target
    return None


def _fix_scale(value, reference):
    """Rescale value by powers of 1000 so it's within ~3x of reference."""
    if not value or not reference:
        return value, False
    for k in (1.0, 1e3, 1e6, 1e9, 1e-3, 1e-6, 1e-9):
        if reference / 3 <= value * k <= reference * 3:
            return value * k, k != 1.0
    return value, False


def parse_facts(facts: dict) -> dict:
    """Return per-fiscal-year metrics keyed by fiscal year (year of the FY end date)."""
    s = {k: (_pick_max if k == "revenue" else _pick)(facts, k) for k in CONCEPTS}
    fy_ends = sorted(set(s["ocf"]) | set(s["ebit"]))
    years = {}
    for end in fy_ends:
        g = lambda k: _near(s[k], end)
        ocf, capex = g("ocf"), g("capex")
        fcf = None if ocf is None else ocf - abs(capex or 0)

        # debt: prefer components, fall back to totals
        noncur, cur, cur_all, stb, tot = (g("debt_noncurrent"), g("debt_current"),
                                         g("debt_current_all"), g("st_borrow"), g("debt_total"))
        if cur_all is not None:
            current = cur_all                      # DebtCurrent already includes ST borrowings
        else:
            current = (cur or 0) + (stb or 0)
        if noncur is not None:
            debt = noncur + current
        elif tot is not None:                      # LongTermDebt includes its current portion
            debt = tot + (stb or 0)
        else:
            debt = current

        ebit, pretax, tax, eq = g("ebit"), g("pretax"), g("tax"), g("equity")
        if ebit is None and pretax is not None:    # some filers don't tag operating income
            ebit = pretax + (g("interest") or 0)
        roic = None
        if ebit is not None and eq is not None:
            rate = (tax / pretax) if (tax is not None and pretax and pretax > 0) else 0.21
            rate = min(max(rate, 0.0), 0.5)        # clamp one-offs (e.g. 2017 Tax Act)
            ic = debt + eq
            if ic > 0:
                roic = ebit * (1 - rate) / ic * 100
        years[end.year] = {
            "end": end, "fcf": fcf, "capex_missing": capex is None, "roic": roic,
            "cash": (g("cash") or 0) + (g("st_inv") or 0), "debt": debt,
            "shares": g("shares_diluted"), "equity": eq, "revenue": g("revenue"),
        }
    return years


# ---- latest quarter FCF vs same quarter last year ---------------------------
def _periods(facts: dict, key: str) -> dict[tuple[date, date], float]:
    """{(start, end): value} for every 10-Q/10-K duration fact, all concepts merged
    (most-preferred concept wins; latest filing wins for restatements)."""
    out, filed = {}, {}
    for rank, c in enumerate(CONCEPTS[key]):
        node = facts.get("facts", {}).get("us-gaap", {}).get(c)
        if not node:
            continue
        for f in node.get("units", {}).get("USD", []):
            form = str(f.get("form", ""))
            if not (form.startswith("10-Q") or form.startswith("10-K")) or "start" not in f:
                continue
            k = (_d(f["start"]), _d(f["end"]))
            if not 80 <= (k[1] - k[0]).days <= 380:
                continue
            tag = (-rank, f.get("filed", ""))
            if k not in filed or tag > filed[k]:
                out[k], filed[k] = float(f["val"]), tag
    return out


def _quarter(series: dict, end: date, tol=4):
    """Value for the ~3-month quarter ending on `end`. Cash-flow statements in 10-Qs are
    year-to-date, so a quarter is often YTD(this quarter) minus YTD(previous quarter)."""
    at_end = [(k, v) for k, v in series.items() if abs((k[1] - end).days) <= tol]
    for k, v in at_end:
        if 80 <= (k[1] - k[0]).days <= 100:
            return v
    for (start, _), ytd in sorted(at_end, key=lambda kv: kv[0][1] - kv[0][0]):
        for (s2, e2), prev in series.items():
            if abs((s2 - start).days) <= tol and 80 <= (end - e2).days <= 100:
                return ytd - prev
    return None


def quarterly_fcf_yoy(facts: dict):
    """(latest quarter FCF, same quarter a year earlier, YoY change, quarter end, note)."""
    ocf, capex = _periods(facts, "ocf"), _periods(facts, "capex")
    if not ocf:
        return None, None, None, None, "No quarterly cash-flow data"
    ends = sorted({k[1] for k in ocf}, reverse=True)
    for end in ends[:3]:                    # latest quarter we can actually compute
        prior_end = next((e for e in ends if abs((end - e).days - 365) <= 10), None)
        if prior_end is None:
            continue
        o1, o0 = _quarter(ocf, end), _quarter(ocf, prior_end)
        if o1 is None or o0 is None:
            continue
        c1, c0 = (_quarter(capex, end), _quarter(capex, prior_end)) if capex else (0.0, 0.0)
        if c1 is None or c0 is None:
            continue
        f1, f0 = o1 - abs(c1), o0 - abs(c0)
        if f0 <= 0:
            return f1, f0, None, end, "Qtr FCF YoY: prior-year quarter FCF was negative"
        return f1, f0, (f1 - f0) / f0, end, None
    return None, None, None, None, "Couldn't isolate the latest quarter's FCF"


# ---- prices ------------------------------------------------------------------
# Free quote sources often block cloud servers, so we try several in turn and
# remember which one works for the rest of the run.
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")


def _web(url: str, timeout=15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept": "*/*",
                                               "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def price_yahoo_chart(t: str):
    for host in ("query1", "query2"):
        try:
            d = json.loads(_web(f"https://{host}.finance.yahoo.com/v8/finance/chart/{t}?range=5d&interval=1d"))
            p = d["chart"]["result"][0]["meta"].get("regularMarketPrice")
            if p:
                return float(p)
        except Exception as e:
            err = e
    raise err


def price_nasdaq(t: str):
    d = json.loads(_web(f"https://api.nasdaq.com/api/quote/{t}/info?assetclass=stocks"))
    s = (d.get("data") or {}).get("primaryData", {}).get("lastSalePrice", "")
    return float(s.replace("$", "").replace(",", "")) if s else None


def price_stooq(t: str):
    raw = _web(f"https://stooq.com/q/l/?s={t.lower()}.us&f=sd2t2ohlcv&h&e=csv").decode()
    rows = list(__import__("csv").DictReader(io.StringIO(raw)))
    c = rows[0].get("Close") if rows else None
    return float(c) if c not in (None, "", "N/D") else None


def price_yfinance(t: str):
    import yfinance as yf
    p = yf.Ticker(t).fast_info.get("last_price")
    return float(p) if p else None


PRICE_SOURCES = [("Yahoo", price_yahoo_chart), ("Nasdaq", price_nasdaq),
                 ("Stooq", price_stooq), ("yfinance", price_yfinance)]
_preferred = []   # source that worked last time goes first


def _short(e):
    return str(getattr(e, "code", "") or type(e).__name__)


def get_price(ticker: str, contact: str = ""):
    """Returns (price, source) or (None, 'why each source failed')."""
    t = ticker.upper().replace(".", "-")
    order = _preferred + [s for s in PRICE_SOURCES if s not in _preferred]
    errors = []
    for name, fn in order:
        try:
            p = fn(t)
            if p and p > 0:
                _preferred[:] = [(name, fn)]
                return p, name
            errors.append(f"{name}: no data")
        except Exception as e:
            errors.append(f"{name}: {_short(e)}")
    return None, "; ".join(errors)


# ---- main entry --------------------------------------------------------------
def fetch(sec: SecClient, ticker: str, price_override: float | None = None, price_fn=None) -> Inputs:
    t = ticker.strip().upper().split(":")[-1]
    cik, name = sec.lookup(t)
    facts = sec.facts(cik)
    yrs = parse_facts(facts)
    x = Inputs(ticker=t, name=name)
    if not yrs:
        x.notes.append("No US-GAAP annual data in SEC filings (foreign or non-standard filer)")
        return x
    recent = sorted(yrs)[-11:]
    x.roic_by_year = {y: yrs[y]["roic"] for y in recent}
    x.fcf_by_year = {y: yrs[y]["fcf"] for y in recent}
    x.revenue_by_year = {y: yrs[y]["revenue"] for y in recent}
    x.qtr_fcf, x.qtr_fcf_prior, x.qtr_fcf_yoy, x.qtr_end, qnote = quarterly_fcf_yoy(facts)
    if qnote:
        x.notes.append(qnote)
    x.detail = {y: {k: (round(v, 1) if isinstance(v, float) else v)
                    for k, v in yrs[y].items() if k not in ("end", "capex_missing")} for y in recent}
    last = yrs[recent[-1]]
    x.fcf, x.fcf_source = last["fcf"], f"FY{recent[-1]}"
    x.cash, x.debt, x.shares = last["cash"], last["debt"], last["shares"]
    if last["capex_missing"]:
        x.notes.append("Capex not found in filings — FCF may be overstated")
    cover = _cover_shares(facts)
    if x.shares is None and cover:
        x.shares = cover
        x.notes.append("Used cover-page share count (diluted count not tagged)")
    else:
        x.shares, fixed = _fix_scale(x.shares, cover)
        if fixed:
            x.notes.append("Share count scale error in SEC filing — auto-corrected")
        split = _split_ratio(x.shares, cover)
        if split:
            x.shares = cover
            label = f"{split:g}-for-1" if split > 1 else f"1-for-{1 / split:g} reverse"
            x.notes.append(f"Stock split since last 10-K ({label}) — used latest share count")
    if x.shares is None:
        x.notes.append("Share count not found")
    if (date.today() - last["end"]).days > 550:
        x.notes.append(f"Latest 10-K is old (FY ending {last['end']})")
    if price_override:
        x.price = price_override
        x.notes.append("Price from your spreadsheet")
    else:
        got = (price_fn or get_price)(t, sec.contact)
        x.price, info = got if isinstance(got, tuple) else (got, "")
        if x.price is None:
            x.notes.append(f"Price fetch failed ({info}) — add a Price column to your spreadsheet")
    # Last-resort sanity check: price / FCF-per-share should be plausible (2x-500x)
    if x.price and x.shares and x.fcf and x.fcf > 0:
        pfcf = x.price / (x.fcf / x.shares)
        if not 2 <= pfcf <= 500:
            for k in (1e3, 1e6, 1e9, 1e-3, 1e-6, 1e-9):
                if 2 <= pfcf * k <= 500:
                    x.shares *= k
                    x.notes.append("Share count looked mis-scaled vs. price — auto-corrected")
                    break
            else:
                x.notes.append(f"Check data: price is {pfcf:,.0f}x FCF per share")
    return x


def friendly_error(e: Exception) -> str:
    code = getattr(e, "code", None)
    if code == 403:
        return "SEC blocked the request — check the contact email in the sidebar"
    if code == 404:
        return "No SEC financial data for this company"
    return str(e)[:150]
