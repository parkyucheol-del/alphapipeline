"""
Daily cache builder for market/risk.btc-range (2026-12-20, revised
2026-12-20 later the same day - see below).

Ported from a separate "crypto daily-analysis" project's collect.py /
analyze.py / backtest.py (see claude/session-log-2026-12-17-risk-btc-range-
pipeline-ported-and-validated.md and claude/design-spec-2026-12-15-risk-btc-
range-endpoint.md in this repo's Claude project docs for the full trail).

REVISION (2026-12-20, same day as first ship): the original version of this
script fetched BTC PriceUSD + CapMVRVCur from CoinMetrics' free Community
API. That API's own docs page states the data is licensed under Creative
Commons BY-NC 4.0 ("NonCommercial") - selling it in a paid API is not
clearly permitted, and the actual current Terms of Use page could not be
read to double check (coinmetrics.io's terms pages now redirect to
talos.com). See claude/compliance-2026-12-20-coinmetrics-commercial-use.md
for the full writeup. Pending a reply to the inquiry sent to CoinMetrics/
Talos, this script now uses ONLY Yahoo Finance's BTC-USD price history -
the same endpoint/trick already proven in
scripts/collect_btc_cycle_metrics.py - and the MVRV-bucket-conditional
90-day downside-risk feature has been dropped entirely (MVRV isn't
available from any free, clearly-licensed source we found). The 30d/90d
volatility-based range + its walk-forward-backtested hit rate only need
BTC's own price, so that part survives unchanged in spirit - the backtest's
state vector just drops its log(mvrv) dimension (5 dims -> 4: drawdown,
30d log-return, RSI14, 30d realized vol) and was re-run from scratch on
Yahoo's price series (hit rates will differ slightly from the CoinMetrics-
sourced 86.5%/80.0% first reported - a different price source and a
different (smaller) state vector naturally shift which historical days
count as "analogs". Re-validate before trusting these numbers in the same
way the original ones were validated.).

Design: one JSON cache (like scripts/collect_btc_cycle_metrics.py), not a
CSV log like scripts/collect_stock_discrepancy.py - this is a derived
snapshot recomputed from scratch each run, not an append-only event log.
The paid endpoint (app/logic.py: get_btc_risk_range) just reads this file;
no live upstream call, no pandas/numpy at app runtime - those stay a
collector-only dependency (this script's own pip install step in
.github/workflows/risk-btc-range-collect.yml), same reasoning as this
project's other GitHub-Actions-fed cache endpoint (market.cycle_compare).

Run: python3 scripts/collect_risk_btc_range.py
"""
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

DATA_PUBLIC = Path(__file__).resolve().parent.parent / "data-public"
CACHE_PATH = DATA_PUBLIC / "risk_btc_range_cache.json"

# Same Yahoo chart endpoint + UA-header trick already proven in
# scripts/collect_btc_cycle_metrics.py and scripts/collect_stock_discrepancy.py.
# Yahoo's chart endpoint 429s on default User-Agent strings.
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/BTC-USD"
YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

LOOK, K, GAP = 120, 12, 60
H = [30, 90]  # 180d excluded - see design-spec doc
# Width multiplier for the price range (mu +/- Z_MULT*sigma). A theoretical
# 80% two-sided normal interval is z=1.2816, but empirically - re-measured
# 2026-12-20 after dropping MVRV from the state vector (see module
# docstring) - that only hit 76.8%/70.1% actual coverage at 30d/90d. Grid-
# searched z in [1.2816 .. 2.5]: z=1.6 is the smallest value clearing 80%
# on BOTH horizons (85.3%/80.8%), so the range is intentionally wider than
# a naive 80% normal interval would suggest - see
# claude/compliance-2026-12-20-coinmetrics-commercial-use.md for the full
# before/after numbers.
Z_MULT = 1.6


def _get(url: str, headers: dict, tries: int = 4) -> bytes:
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as exc:
            print(f"  retry {i} {url[:90]} {exc}", file=sys.stderr)
            time.sleep(3 * (i + 1))
    raise RuntimeError("failed " + url)


def fetch_btc_series() -> pd.DataFrame:
    """Yahoo Finance BTC-USD, full daily history. Replaces the original
    CoinMetrics Community API fetch - see module docstring.

    NOTE: `range=max` silently returns MONTHLY bars for this ticker (Yahoo
    auto-coarsens interval=1d once a range spans this many years - confirmed
    live 2026-12-20, `meta.dataGranularity` came back "1mo" despite the
    request). Explicit period1/period2 timestamps keep it at true daily
    granularity (confirmed live: 4478 daily bars, 2014-09-17 to today)."""
    period2 = int(time.time())
    period1 = 1230768000  # 2009-01-01 - BTC-USD's own first trade date on
    # Yahoo is 2014-09-17 (meta.firstTradeDate); starting the request well
    # before that just returns whatever Yahoo actually has.
    d = json.loads(_get(
        YAHOO_CHART_URL + f"?interval=1d&period1={period1}&period2={period2}",
        YAHOO_HEADERS,
    ))
    result = d["chart"]["result"][0]
    ts = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    rows = [
        [datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"), c]
        for t, c in zip(ts, closes) if c is not None
    ]
    df = pd.DataFrame(rows, columns=["date", "PriceUSD"])
    df["date"] = pd.to_datetime(df["date"])
    # Yahoo sometimes has same-day duplicate bars intraday-fetch artifacts -
    # keep the last one per calendar day.
    df = df.drop_duplicates(subset="date", keep="last")
    return df.set_index("date").apply(pd.to_numeric, errors="coerce")


def build_btc_daily(b: pd.DataFrame) -> pd.DataFrame:
    """date, price, drawdown, vol30, rsi14 - the only columns the backtest's
    (MVRV-free) state vector needs (formulas copied verbatim from the
    source project's analyze.py, minus the mvrv column)."""
    b = b[b.PriceUSD.notna()].copy()
    p = b.PriceUSD
    btc = pd.DataFrame(index=b.index)
    btc["price"] = p
    ath = p.cummax()
    btc["drawdown"] = p / ath - 1
    lr = np.log(p).diff()
    btc["vol30"] = lr.rolling(30).std() * np.sqrt(365)
    d = p.diff()
    up = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    btc["rsi14"] = 100 - 100 / (1 + up / dn)
    return btc


def forecast(lp, S, X, t, h, k=K):
    """Walk-forward analog forecast for horizon h made on day index t,
    using only info <= t (no look-ahead). Formulas copied verbatim from
    the source project's backtest.py (state vector X here has 4 columns,
    not 5 - no mvrv)."""
    hi = t - h
    lo = LOOK - 1
    if hi - lo < 200:
        return None
    idx = np.arange(lo, hi + 1)
    idx = idx[~np.isnan(S[idx, 0])]
    hist = X[: t + 1]
    mu, sd = np.nanmean(hist, axis=0), np.nanstd(hist, axis=0) + 1e-9
    zt = (X[t] - mu) / sd
    zc = (X[idx] - mu) / sd
    ok = ~np.isnan(zt)
    if ok.sum() < 3:
        return None
    zc_ok = zc[:, ok]
    valid = ~np.isnan(zc_ok).any(axis=1)
    idx, zc_ok = idx[valid], zc_ok[valid]
    if len(idx) < 50:
        return None
    sdist = np.sqrt(np.mean((S[idx] - S[t]) ** 2, axis=1))
    vdist = np.sqrt(np.mean((zc_ok - zt[ok]) ** 2, axis=1))
    score = 0.5 * sdist / np.median(sdist) + 0.5 * vdist / np.median(vdist)
    order = np.argsort(score)
    picked = []
    for j in order:
        i = idx[j]
        if all(abs(i - pp) >= GAP for pp, _ in picked):
            picked.append((i, score[j]))
        if len(picked) >= k:
            break
    fr = np.array([np.exp(lp[i + h] - lp[i]) - 1 for i, _ in picked])
    return {"fr": fr}


def run_backtest(btc: pd.DataFrame) -> dict:
    btc = btc[btc.price.notna()]
    dates = btc.index
    N = len(btc)
    lp = np.log(btc.price.values)

    S = np.full((N, LOOK), np.nan)
    for i in range(LOOK - 1, N):
        w = lp[i - LOOK + 1 : i + 1]
        S[i] = (w - w.mean()) / (w.std() + 1e-9)
    ret30 = pd.Series(lp).diff(30).values
    # 4-dim state vector - log(mvrv) dropped (see module docstring).
    X = np.column_stack([btc.drawdown.values, ret30, btc.rsi14.values, btc.vol30.values])

    start = np.searchsorted(dates, pd.Timestamp("2014-01-01"))
    weekly = list(range(start, N, 7))
    if weekly[-1] != N - 1:
        weekly.append(N - 1)

    rows = []
    for t in weekly:
        row = {"t": t}
        for h in H:
            f = forecast(lp, S, X, t, h)
            if f is None:
                continue
            fr = f["fr"]
            actual = float(np.exp(lp[t + h] - lp[t]) - 1) if t + h < N else None
            hi = t - h
            past = lp[h : hi + h + 1] - lp[: hi + 1]
            lr_full = np.nanstd(np.diff(lp[: t + 1])) * np.sqrt(365)
            v = btc.vol30.values[t]
            sig = (0.5 * (v if not np.isnan(v) else lr_full) + 0.5 * lr_full) * np.sqrt(h / 365)
            mu = float(np.median(past))
            row[f"vlo_{h}"] = float(np.exp(mu - Z_MULT * sig) - 1)
            row[f"vhi_{h}"] = float(np.exp(mu + Z_MULT * sig) - 1)
            row[f"act_{h}"] = actual
        rows.append(row)
    fc = pd.DataFrame(rows)

    horizons = {}
    for h in H:
        d = fc.dropna(subset=[f"vlo_{h}", f"act_{h}"])
        horizons[str(h)] = {
            "range_low_pct": None,
            "range_high_pct": None,
            "hit_rate_pct": round(float(((d[f"act_{h}"] >= d[f"vlo_{h}"]) & (d[f"act_{h}"] <= d[f"vhi_{h}"])).mean()) * 100, 1),
            "sample_count": int(len(d)),
        }

    last = fc.iloc[-1]
    for h in H:
        horizons[str(h)]["range_low_pct"] = round(float(last[f"vlo_{h}"]), 4)
        horizons[str(h)]["range_high_pct"] = round(float(last[f"vhi_{h}"]), 4)

    return {
        "horizons": horizons,
        "asof_date": dates[-1].strftime("%Y-%m-%d"),
    }


def main() -> None:
    raw = fetch_btc_series()
    btc = build_btc_daily(raw)
    bt = run_backtest(btc)

    last = btc.iloc[-1]
    result = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "spot_price_usd": round(float(last.price), 2),
        **bt,
        "data_source": "Yahoo Finance (BTC-USD daily close, full history); weekly walk-forward backtest since 2014",
        "data_ok": pd.notna(last.price) and bool(bt["horizons"]),
    }

    DATA_PUBLIC.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    print(f"\nwrote cache to {CACHE_PATH} (data_ok={result['data_ok']})")


if __name__ == "__main__":
    main()
