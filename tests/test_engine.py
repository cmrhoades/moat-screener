"""Run: python -m pytest tests -q   (offline — uses a fake roic.ai client)."""
from types import SimpleNamespace as NS

from engine import analysis as A
from engine.data import fetch


def test_veev_matches_earlier_manual_run():
    # Same inputs we used by hand in Aug 2026: bear 194.27 / base 263.13 / bull 330.55
    x = A.Inputs("VEEV", price=186.24, fcf=1415, cash=6561, debt=96, shares=167)
    r = A.analyze(x)
    assert round(r["iv_bear"], 2) == 194.27
    assert round(r["iv_base"], 2) == 263.13
    assert round(r["iv_bull"], 2) == 330.55
    assert r["valuation"] == "Strongly Undervalued"


def test_implied_cagr_matches_earlier():
    # FIX at $1,733.60 implied 17.2%; VEEV at $234.69 implied 5.3%
    assert round(A.implied_cagr(1030, 982, 483, 35, 1733.60) * 100, 1) == 17.2
    assert round(A.implied_cagr(1415, 6561, 96, 167, 234.69) * 100, 1) == 5.3


def test_roic_and_erosion():
    good = {y: 20.0 for y in range(2016, 2026)}
    assert A.roic_test(good)["roic_test"] == "Pass"
    assert A.erosion_test(good)["erosion_test"] == "Pass"
    eroding = {**{y: 30.0 for y in range(2016, 2021)}, **{y: 15.0 for y in range(2021, 2026)}}
    assert A.roic_test(eroding)["roic_test"] == "Pass"          # 7-yr avg ~19%
    assert A.erosion_test(eroding)["erosion_test"] == "Fail"    # 15 < 0.8*30
    weak = {y: 8.0 for y in range(2016, 2026)}
    assert A.roic_test(weak)["roic_test"] == "Fail"
    short = {2024: 20.0, 2025: 22.0}                            # free-plan history
    assert A.roic_test(short)["roic_test"] == "Insufficient data"
    assert A.erosion_test(short)["erosion_test"] == "Insufficient data"


def test_actual_cagr():
    fix = {2020: 262, 2021: 158, 2022: 253, 2023: 545, 2024: 738, 2025: 1031}
    assert round(A.actual_cagr(fix)[0] * 100, 1) == 31.5      # matches earlier FIX calc
    assert A.actual_cagr({2020: -5, 2025: 100})[0] is None


def test_negative_fcf_skips_valuation():
    r = A.analyze(A.Inputs("X", price=10, fcf=-5, shares=1))
    assert r["valuation"] == "N/A (negative FCF)"


def _fact(start, end, val, form="10-K", filed=None):
    f = {"end": end, "val": val, "form": form, "filed": filed or end[:4] + "-12-31", "accn": "x"}
    if start:
        f["start"] = start
    return f


def sec_fixture():
    """Company with a Jan 31 fiscal year end, in SEC companyfacts JSON shape."""
    g = {}
    def add(concept, rows, unit="USD"):
        g.setdefault(concept, {"units": {unit: []}})["units"][unit] += rows
    for y in range(2015, 2027):          # FY ends Jan 31 of year y
        s, e = f"{y-1}-02-01", f"{y}-01-31"
        k = y - 2015
        ocf, capex = 200 * 1.1 ** k, 50 * 1.1 ** k
        dur = lambda c, v: add(c, [_fact(s, e, v)])
        dur("NetCashProvidedByUsedInOperatingActivities", ocf)
        dur("PaymentsToAcquirePropertyPlantAndEquipment", capex)
        dur("OperatingIncomeLoss", 300.0)
        dur("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", 280.0)
        dur("IncomeTaxExpenseBenefit", 56.0)    # 20% tax
        add("WeightedAverageNumberOfDilutedSharesOutstanding", [_fact(s, e, 10.0)], unit="shares")
        inst = lambda c, v: add(c, [_fact(None, e, v)])
        inst("StockholdersEquity", 900.0)
        inst("LongTermDebtNoncurrent", 80.0)
        inst("LongTermDebtCurrent", 20.0)
        inst("CashAndCashEquivalentsAtCarryingValue", 50.0)
        inst("ShortTermInvestments", 10.0)
    # noise that must be ignored: a quarterly 10-Q, and a restated older year from a later 10-K
    add("NetCashProvidedByUsedInOperatingActivities", [_fact("2025-02-01", "2025-04-30", 999999, form="10-Q")])
    add("OperatingIncomeLoss", [_fact("2015-02-01", "2016-01-31", 300.0, filed="2018-03-01")])
    return {"cik": 1, "entityName": "Test Co", "facts": {"us-gaap": g}}


class FakeSec:
    contact = "me@example.com"
    def lookup(self, t):
        if t == "BAD":
            raise LookupError("'BAD' isn't an SEC-registered US filer")
        return 1, "Test Co"
    def facts(self, cik):
        return sec_fixture()


def test_sec_parse_and_analyze_end_to_end():
    from engine.data import parse_facts
    yrs = parse_facts(sec_fixture())
    assert sorted(yrs)[0] == 2015 and sorted(yrs)[-1] == 2026      # Jan FYE -> labelled by end year
    y = yrs[2026]
    assert round(y["fcf"], 2) == round(150 * 1.1 ** 11, 2)          # OCF - capex, 10-Q ignored
    assert round(y["roic"], 2) == round(300 * 0.8 / (100 + 900) * 100, 2)   # 24.0%
    assert y["cash"] == 60.0 and y["debt"] == 100.0 and y["shares"] == 10.0

    x = fetch(FakeSec(), "tst", price_fn=lambda t, c: 400.0)
    assert x.price == 400.0 and x.fcf_source == "FY2026"
    r = A.analyze(x)
    assert r["roic_test"] == "Pass" and r["erosion_test"] == "Pass"
    assert round(r["actual_fcf_cagr_5y"] * 100, 1) == 10.0
    assert r["valuation"] in {"Strongly Undervalued", "Probably Undervalued", "Fairly Valued",
                              "Probably Overvalued", "Strongly Overvalued"}


def test_price_override_and_negative_equity():
    x = fetch(FakeSec(), "tst", price_override=123.0, price_fn=lambda t, c: 1 / 0)
    assert x.price == 123.0 and "Price from your spreadsheet" in x.notes
    from engine.data import parse_facts
    fx = sec_fixture()
    fx["facts"]["us-gaap"]["StockholdersEquity"]["units"]["USD"][-1]["val"] = -500.0  # buybacks
    assert parse_facts(fx)[2026]["roic"] is None                    # blank -> flagged, not failed


def test_unknown_ticker_raises():
    import pytest
    with pytest.raises(LookupError):
        fetch(FakeSec(), "BAD")


def test_revenue_cagr_uses_total_across_tag_switch():
    """Revenue tagged 'Revenues' early, then a sub-total + total later: use the total."""
    fx = sec_fixture()
    g = fx["facts"]["us-gaap"]
    for y in range(2015, 2027):
        s, e, rev = f"{y-1}-02-01", f"{y}-01-31", 1000 * 1.08 ** (y - 2015)
        tag = "Revenues" if y < 2021 else "RevenueFromContractWithCustomerExcludingAssessedTax"
        g.setdefault(tag, {"units": {"USD": []}})["units"]["USD"].append(_fact(s, e, rev))
        if y >= 2021:   # a smaller product-only line that must be ignored
            g.setdefault("SalesRevenueGoodsNet", {"units": {"USD": []}})["units"]["USD"].append(_fact(s, e, rev / 3))
    class S(FakeSec):
        def facts(self, cik): return fx
    r = A.analyze(fetch(S(), "tst", price_fn=lambda t, c: 400.0))
    assert round(r["revenue_cagr_5y"] * 100, 1) == 8.0
    assert r["actual_fcf_cagr_5y"] is not None


def _add_quarters(fx, fy_start_year, q_ocf, q_capex, filed):
    """Add 10-Q year-to-date cash-flow facts (calendar fiscal year) for quarters given."""
    g = fx["facts"]["us-gaap"]
    ends = ["03-31", "06-30", "09-30"]
    s = f"{fy_start_year}-01-01"
    for i in range(len(q_ocf)):
        e = f"{fy_start_year}-{ends[i]}"
        for c, q in (("NetCashProvidedByUsedInOperatingActivities", q_ocf),
                     ("PaymentsToAcquirePropertyPlantAndEquipment", q_capex)):
            g[c]["units"]["USD"].append(_fact(s, e, sum(q[:i + 1]), form="10-Q", filed=filed))


def test_ytd_fcf_yoy():
    from engine.data import ytd_fcf_yoy
    fx = sec_fixture()
    _add_quarters(fx, 2025, [100, 120, 130], [20, 20, 30], "2025-11-01")   # 9-mo FCF 280
    _add_quarters(fx, 2026, [110, 150, 160], [20, 30, 35], "2026-11-01")   # 9-mo FCF 335
    cur, prior, yoy, end, months, note = ytd_fcf_yoy(fx)
    assert (cur, prior, months, end.isoformat(), note) == (335, 280, 9, "2026-09-30", None)
    assert round(yoy, 4) == round(55 / 280, 4)


def test_ytd_after_10k_is_full_year():
    from engine.data import ytd_fcf_yoy
    fx = {"facts": {"us-gaap": {
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
            _fact("2024-01-01", "2024-09-30", 300, form="10-Q"), _fact("2024-01-01", "2024-12-31", 420),
            _fact("2025-01-01", "2025-09-30", 330, form="10-Q"), _fact("2025-01-01", "2025-12-31", 480)]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
            _fact("2024-01-01", "2024-12-31", 80), _fact("2025-01-01", "2025-12-31", 90)]}}}}}
    cur, prior, yoy, end, months, note = ytd_fcf_yoy(fx)
    assert (cur, prior, months, round(yoy, 3)) == (390, 340, 12, round(50 / 340, 3))


def test_ytd_negative_prior_gives_note():
    from engine.data import ytd_fcf_yoy
    fx = sec_fixture()
    _add_quarters(fx, 2025, [10], [50], "2025-05-01")
    _add_quarters(fx, 2026, [80], [20], "2026-05-01")
    cur, prior, yoy, end, months, note = ytd_fcf_yoy(fx)
    assert cur == 60 and prior == -40 and yoy is None and "negative" in note


def test_price_falls_through_sources_and_fmp_needs_key():
    import engine.data as D
    D._preferred.clear()
    calls = []
    def bad(t): calls.append("bad"); raise OSError("blocked")
    def good(t): calls.append("good"); return 123.4
    old = D.PRICE_SOURCES[:]
    try:
        D.set_fmp_key("")
        D.PRICE_SOURCES[:] = [("FMP", bad), ("Yahoo", bad), ("Nasdaq", good)]
        assert D.get_price("x") == (123.4, "Nasdaq")
        assert calls == ["bad", "good"]                 # FMP skipped without a key
    finally:
        D.PRICE_SOURCES[:] = old
        D._preferred.clear()


def test_ytd_works_when_recent_capex_untagged_veev_style():
    from engine.data import ytd_fcf_yoy
    fx = sec_fixture()
    g = fx["facts"]["us-gaap"]
    for y, q in ((2025, [100, 120, 130]), (2026, [110, 150, 160])):
        for i in range(3):
            g["NetCashProvidedByUsedInOperatingActivities"]["units"]["USD"].append(
                _fact(f"{y}-01-01", f"{y}-{['03-31','06-30','09-30'][i]}", sum(q[:i + 1]), form="10-Q"))
    cur, prior, yoy, end, months, note = ytd_fcf_yoy(fx)     # capex only exists in old 10-Ks
    assert (cur, prior, months) == (420, 350, 9) and round(yoy, 2) == 0.2 and "capex" in note


def test_cagr_shortens_window_past_negative_start():
    fcf = {2020: -50, 2021: 100, 2022: 120, 2023: 140, 2024: 150, 2025: 200}
    cagr, note = A.actual_cagr(fcf)
    assert round(cagr, 4) == round(2 ** (1 / 4) - 1, 4)
    assert "4 yrs" in note and "2020" in note and "negative" in note
    assert A.actual_cagr({2020: -5, 2021: -1, 2022: -1, 2023: 10, 2025: 20})[0] is None   # < 3 yrs
    assert A.actual_cagr({2020: 10, 2025: -3})[0] is None                                   # latest negative


def test_scenarios_from_actual_cagr():
    sc = A.scenarios(0.10)
    assert [round(sc[k][0], 4) for k in ("bear", "base", "bull")] == [0.07, 0.10, 0.13]
    capped = A.scenarios(0.315)
    assert [round(capped[k][0], 4) for k in ("bear", "base", "bull")] == [0.084, 0.12, 0.156]
    assert A.scenarios(0.315)["base"][0] == 0.12 and "capped" in A.scenarios(0.315)["_basis"]
    assert A.scenarios(-0.05)["bull"][0] == 0.0
    assert A.scenarios(None)["base"] == (0.07, 0.025)
    # analyze uses them: 10%/yr FCF history -> base IV at 10% growth
    r = A.analyze(A.Inputs("T", price=50, fcf=161.051, shares=10,
                           fcf_by_year={2020: 100, 2025: 161.051}))
    assert round(r["growth_base"], 4) == 0.10 and round(r["growth_bear"], 4) == 0.07
    assert round(r["iv_base"], 2) == round(A.intrinsic_value_per_share(161.051, 0, 0, 10, 0.10, 0.025), 2)
