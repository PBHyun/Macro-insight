"""Market Monitor 데이터 수집기.

GitHub Actions에서 하루 2회 실행되어 docs/data/market.json 을 갱신합니다.
각 섹션은 독립적으로 수집되며, 한 섹션이 실패하면 직전 값을 그대로 유지합니다.

환경변수(선택):
  ECOS_API_KEY     한국은행 ECOS 인증키 (국고채 금리, 한국 CPI)
  DATA_GO_KR_KEY   공공데이터포털 인증키 (관세청 품목별 수출)
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import sys
import traceback
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from pathlib import Path

import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).parent))
import config as C  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "data" / "market.json"
CAL_STORE = ROOT / "docs" / "data" / "calendar_store.json"
KR_EVENTS = ROOT / "config" / "kr_events.json"

KST = timezone(timedelta(hours=9))
NOW = datetime.now(KST)
TODAY = NOW.date()
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
ERRORS: list[str] = []


def log(msg: str) -> None:
    print(f"[{datetime.now(KST):%H:%M:%S}] {msg}", flush=True)


def get(url: str, **kw) -> requests.Response:
    headers = {**UA, **kw.pop("headers", {})}
    r = requests.get(url, headers=headers, timeout=kw.pop("timeout", 20), **kw)
    r.raise_for_status()
    return r


def r2(x, n=2):
    if x is None:
        return None
    try:
        if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
            return None
        return round(float(x), n)
    except (TypeError, ValueError):
        return None


# ─────────────────────────────────────────────────────────────
# 시계열 공통 계산
# ─────────────────────────────────────────────────────────────
def _asof(s: pd.Series, when: pd.Timestamp):
    sub = s[s.index <= when]
    return sub.iloc[-1] if len(sub) else None


def stats(s: pd.Series, mode: str = "pct") -> dict | None:
    """마지막 값과 1D/1W/1M/3M/6M/1Y/YTD 변화. mode=pct(수익률 %) / bp(금리 bp)."""
    s = s.dropna()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    if len(s) < 2:
        return None
    last_dt, last = s.index[-1], float(s.iloc[-1])

    def chg(base):
        if base is None or pd.isna(base):
            return None
        base = float(base)
        if mode == "bp":
            return r2((last - base) * 100, 1)
        return r2((last / base - 1) * 100) if base else None

    ytd_base = _asof(s, pd.Timestamp(last_dt.year - 1, 12, 31))
    out = {
        "value": r2(last, 4 if abs(last) < 10 else 2),
        "date": last_dt.strftime("%Y-%m-%d"),
        "d1": chg(s.iloc[-2]),
        "w1": chg(_asof(s, last_dt - pd.Timedelta(days=7))),
        "m1": chg(_asof(s, last_dt - pd.DateOffset(months=1))),
        "m3": chg(_asof(s, last_dt - pd.DateOffset(months=3))),
        "m6": chg(_asof(s, last_dt - pd.DateOffset(months=6))),
        "y1": chg(_asof(s, last_dt - pd.DateOffset(years=1))),
        "ytd": chg(ytd_base),
    }
    if mode == "pct":
        out["d1abs"] = r2(last - float(s.iloc[-2]), 4 if abs(last) < 10 else 2)
    return out


def series_points(s: pd.Series, days: int = 400, nd: int = 4) -> list:
    s = s.dropna()
    s = s[s.index >= s.index[-1] - pd.Timedelta(days=days)] if len(s) else s
    return [[d.strftime("%Y-%m-%d"), r2(v, nd)] for d, v in s.items()]


# ─────────────────────────────────────────────────────────────
# 소스별 수집기
# ─────────────────────────────────────────────────────────────
_YF_CACHE: dict[str, pd.Series] = {}


def yahoo(tickers: list[str]) -> dict[str, pd.Series]:
    """야후 파이낸스 종가 (2년치). 캐시 사용."""
    import yfinance as yf

    need = [t for t in dict.fromkeys(tickers) if t not in _YF_CACHE]
    if need:
        log(f"yahoo: {len(need)} tickers")
        df = yf.download(need, period="2y", interval="1d", auto_adjust=False,
                         progress=False, group_by="column", threads=True)
        close = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]].rename(columns={"Close": need[0]})
        for t in need:
            if t in close.columns:
                s = close[t].dropna()
                s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
                if len(s):
                    _YF_CACHE[t] = s
            if t not in _YF_CACHE:
                ERRORS.append(f"야후 데이터 없음: {t}")
    return {t: _YF_CACHE[t] for t in tickers if t in _YF_CACHE}


_FRED_FAILS = [0]


def fred(series_id: str, start: str = "2015-01-01") -> pd.Series:
    """FRED 시계열. FRED_API_KEY가 있으면 공식 API, 없으면 CSV(느리거나 막힐 수 있음)."""
    key = os.environ.get("FRED_API_KEY")
    if key:
        js = get("https://api.stlouisfed.org/fred/series/observations",
                 params={"series_id": series_id, "api_key": key, "file_type": "json",
                         "observation_start": start}).json()
        s = pd.Series({pd.Timestamp(o["date"]): o["value"] for o in js.get("observations", [])})
        return pd.to_numeric(s, errors="coerce").dropna()
    if _FRED_FAILS[0] >= 3:
        raise RuntimeError("FRED CSV 연속 실패로 건너뜀 (FRED_API_KEY 등록 권장)")
    try:
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}"
        df = pd.read_csv(io.StringIO(get(url, timeout=15).text))
    except Exception:
        _FRED_FAILS[0] += 1
        raise
    _FRED_FAILS[0] = 0
    dcol = df.columns[0]
    s = pd.to_numeric(df[series_id], errors="coerce")
    s.index = pd.to_datetime(df[dcol])
    return s.dropna()


def us_treasury() -> pd.DataFrame:
    """미 재무부 일별 국채 수익률 (FRED 대신 사용)."""
    frames = []
    for y in (TODAY.year - 2, TODAY.year - 1, TODAY.year):
        url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
               f"daily-treasury-rates.csv/{y}/all?type=daily_treasury_yield_curve"
               f"&field_tdr_date_value={y}&page&_format=csv")
        try:
            frames.append(pd.read_csv(io.StringIO(get(url).text)))
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"미 재무부 {y}: {e}")
    if not frames:
        raise RuntimeError("미 재무부 데이터 없음")
    df = pd.concat(frames)
    df["Date"] = pd.to_datetime(df["Date"])
    return df.drop_duplicates("Date").set_index("Date").sort_index().apply(pd.to_numeric, errors="coerce")


def ecos(stat: str, cycle: str, item: str, start: str, end: str) -> pd.Series:
    key = os.environ.get("ECOS_API_KEY")
    if not key:
        raise RuntimeError("ECOS_API_KEY 미설정")
    url = (f"https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/10000/"
           f"{stat}/{cycle}/{start}/{end}/{item}")
    js = get(url).json()
    rows = js.get("StatisticSearch", {}).get("row", [])
    if not rows:
        raise RuntimeError(f"ECOS 응답 없음 {stat}/{item}: {str(js)[:200]}")
    fmt = {"D": "%Y%m%d", "M": "%Y%m"}[cycle]
    s = pd.Series({datetime.strptime(r["TIME"], fmt): float(r["DATA_VALUE"]) for r in rows})
    return s.sort_index()


def ecos_item_codes(stat: str) -> dict[str, str]:
    """ECOS 통계표의 항목 이름 → 항목코드 (코드가 바뀌어도 이름으로 찾기 위함)."""
    key = os.environ.get("ECOS_API_KEY")
    if not key:
        return {}
    try:
        js = get(f"https://ecos.bok.or.kr/api/StatisticItemList/{key}/json/kr/1/500/{stat}").json()
        rows = js.get("StatisticItemList", {}).get("row", [])
        return {re.sub(r"\s+", "", r.get("ITEM_NAME", "")): r.get("ITEM_CODE") for r in rows}
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"ECOS 항목목록 {stat}: {e}")
        return {}


def jgb() -> pd.DataFrame:
    base = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/"
    frames = []
    for name in ("historical/jgbcme_all.csv", "jgbcme.csv"):
        try:
            txt = get(base + name, timeout=60).content.decode("utf-8", "ignore")
            df = pd.read_csv(io.StringIO(txt), skiprows=1)
            df = df.rename(columns={df.columns[0]: "Date"})
            df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
            frames.append(df.dropna(subset=["Date"]))
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"JGB {name}: {e}")
    if not frames:
        raise RuntimeError("JGB 데이터 없음")
    df = pd.concat(frames).drop_duplicates("Date", keep="last").set_index("Date").sort_index()
    df = df[df.index >= pd.Timestamp(TODAY - timedelta(days=800))]
    return df.apply(pd.to_numeric, errors="coerce")


def brazil_10y() -> tuple[pd.Series, str]:
    """NTN-F(Tesouro Prefixado c/ Juros Semestrais) 중 만기가 10년에 가장 가까운 종목의 매수 금리."""
    url = ("https://www.tesourotransparente.gov.br/ckan/dataset/df56aa42-484a-4a59-8184-7676580c81e3/"
           "resource/796d2059-14e9-44e3-80c9-2d9e30b405c1/download/PrecoTaxaTesouroDireto.csv")
    try:
        df = pd.read_csv(io.BytesIO(get(url, timeout=120).content), sep=";", decimal=",", encoding="latin1")
        df.columns = [c.strip() for c in df.columns]
        df = df[df["Tipo Titulo"].str.contains("Juros Semestrais", na=False)
                & df["Tipo Titulo"].str.contains("Prefixado", na=False)]
        df["base"] = pd.to_datetime(df["Data Base"], dayfirst=True)
        df["mat"] = pd.to_datetime(df["Data Vencimento"], dayfirst=True)
        df = df[df["base"] >= pd.Timestamp(TODAY - timedelta(days=800))]
        df["gap"] = ((df["mat"] - df["base"]).dt.days / 365.25 - 10).abs()
        pick = df.sort_values("gap").groupby("base").head(1).set_index("base").sort_index()
        return pd.to_numeric(pick["Taxa Compra Manha"], errors="coerce").dropna(), "NTN-F 근사(Tesouro Direto)"
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"브라질 NTN-F: {e} → FRED 월간 장기금리로 대체")
        return fred("IRLTLT01BRM156N", "2020-01-01"), "OECD 장기금리(월간, FRED)"


# ─────────────────────────────────────────────────────────────
# 섹션 빌더
# ─────────────────────────────────────────────────────────────
RATE_SERIES: dict[str, pd.Series] = {}


def build_rates() -> list:
    groups = []
    # 한국
    items = []
    start = (TODAY - timedelta(days=800)).strftime("%Y%m%d")
    end = TODAY.strftime("%Y%m%d")
    names = ecos_item_codes("817Y002")
    for name, code in C.KR_RATES:
        yrs = re.search(r"(\d+)년", name).group(1)
        code = names.get(f"국고채({yrs}년)", code)
        try:
            s = ecos("817Y002", "D", code, start, end)
            if yrs == "10":
                RATE_SERIES["KR10Y"] = s
            items.append({"name": name, **stats(s, "bp"), "series": series_points(s, nd=3)})
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"{name}: {e}")
    if items:
        groups.append({"group": "한국", "source": "한국은행 ECOS", "items": items})
    # 미국
    items, src = [], "미 재무부"
    try:
        ust = us_treasury()
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"미 재무부: {e}")
        ust, src = None, "FRED"
    for name, sid in C.US_RATES:
        try:
            col = {"DGS3": "3 Yr", "DGS10": "10 Yr", "DGS30": "30 Yr"}.get(sid)
            if ust is not None and col in ust.columns:
                s = ust[col].dropna()
            else:
                s = fred(sid, (TODAY - timedelta(days=800)).isoformat())
            if sid == "DGS10":
                RATE_SERIES["US10Y"] = s
            items.append({"name": name, **stats(s, "bp"), "series": series_points(s, nd=3)})
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"{name}: {e}")
    if items:
        groups.append({"group": "미국", "source": src, "items": items})
    # 일본
    try:
        df = jgb()
        items = []
        for name, col in C.JP_RATES:
            if col in df.columns:
                s = df[col].dropna()
                items.append({"name": name, **stats(s, "bp"), "series": series_points(s, nd=3)})
        if items:
            groups.append({"group": "일본", "source": "일본 재무성", "items": items})
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"JGB: {e}")
    # 브라질
    try:
        s, src = brazil_10y()
        groups.append({"group": "브라질", "source": src,
                       "items": [{"name": "브라질 10년", **stats(s, "bp"), "series": series_points(s, nd=3)}]})
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"브라질 금리: {e}")
    # 스프레드
    if "KR10Y" in RATE_SERIES and "US10Y" in RATE_SERIES:
        sp = (RATE_SERIES["KR10Y"] - RATE_SERIES["US10Y"]).dropna()
        if len(sp) > 2:
            groups.append({"group": "스프레드", "source": "계산값",
                           "items": [{"name": "한-미 10년", **stats(sp, "bp"), "series": series_points(sp, nd=3)}]})
    return groups


def build_simple(rows: list[tuple[str, str, float]]) -> list:
    data = yahoo([t for _, t, _ in rows])
    out = []
    for name, t, mult in rows:
        s = data.get(t)
        if (s is None or len(s.dropna()) < 30) and re.fullmatch(r"[A-Z]{3}KRW=X", t):
            # 원화 교차환율이 비면 달러 환율로 계산: (원/달러) ÷ (외화/달러)
            base = yahoo(["KRW=X", f"{t[:3]}=X"])
            if len(base) == 2:
                s = (base["KRW=X"] / base[f"{t[:3]}=X"]).dropna()
        if s is None:
            continue
        st = stats(s * mult)
        if st:
            out.append({"name": name, "ticker": t, **st, "series": series_points(s * mult)})
    return out


def build_fx() -> list:
    return build_simple(C.FX)


def build_assets() -> list:
    groups = []
    for g, rows in C.ASSETS:
        items = build_simple([(n, t, 1) for n, t in rows])
        if items:
            groups.append({"group": g, "items": items})
    return groups


def us_holdings(t: str) -> list:
    import yfinance as yf
    try:
        th = yf.Ticker(t).funds_data.top_holdings
        return [{"name": str(r.get("Name", idx)), "symbol": str(idx),
                 "weight": r2(float(r.get("Holding Percent", 0)) * 100)}
                for idx, r in th.head(5).iterrows()]
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"보유종목 {t}: {e}")
        return []


def kr_holdings(code: str) -> list:
    try:
        js = get(f"https://m.stock.naver.com/api/stock/{code}/etfAnalysis").json()
        rows = js.get("etfTop10MajorConstituentAssets") or []
        return [{"name": r.get("itemName"), "symbol": r.get("itemCode"),
                 "weight": r2(float(str(r.get("etfWeight", "0")).replace("%", "")))} for r in rows[:5]]
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"보유종목 {code}: {e}")
        return []


def build_sectors() -> dict:
    def block(rows, bench_ticker, holder):
        data = yahoo([t for t, _ in rows])
        bench = data.get(bench_ticker)
        bstats = stats(bench) if bench is not None else None
        items = []
        for t, name in rows:
            if t not in data:
                continue
            s = data[t]
            st = stats(s)
            if not st:
                continue
            rel = {k: r2(st[k] - bstats[k]) if (bstats and st.get(k) is not None and bstats.get(k) is not None) else None
                   for k in ("w1", "m1", "m3", "m6", "y1", "ytd")}
            s1 = s[s.index >= s.index[-1] - pd.Timedelta(days=365)]
            idx = (s1 / s1.iloc[0] * 100)
            items.append({"ticker": t.replace(".KS", ""), "name": name, **st, "rel": rel,
                          "series": series_points(idx, 370, 2), "holdings": holder(t)})
        bser = None
        if bench is not None:
            b1 = bench[bench.index >= bench.index[-1] - pd.Timedelta(days=365)]
            bser = series_points(b1 / b1.iloc[0] * 100, 370, 2)
        return {"bench": bench_ticker.replace(".KS", ""), "benchSeries": bser, "items": items}

    us = block(C.US_SECTORS, "SPY", us_holdings)
    kr_rows = [(f"{c}.KS", n) for c, n in C.KR_SECTORS]
    kr = block(kr_rows, "069500.KS", lambda t: kr_holdings(t.replace(".KS", "")))
    return {"us": us, "kr": kr}


def build_ticker_bar() -> list:
    data = yahoo([k for _, src, k in C.TICKER_BAR if src == "yahoo"])
    out = []
    for name, src, key in C.TICKER_BAR:
        s = None
        if src == "yahoo" and key in data:
            s = data[key] * (100 if key == "JPYKRW=X" else 1)
        elif src == "rate":
            s = RATE_SERIES.get(key)
        if s is None or len(s.dropna()) < 2:
            continue
        st = stats(s, "bp" if src == "rate" else "pct")
        if not st:
            continue
        out.append({"name": name, "kind": src, "value": st["value"], "d1": st["d1"],
                    "spark": [p[1] for p in series_points(s, 30)]})
    return out


# ── 시장 심리 ────────────────────────────────────────────────
def label_fg(v):
    if v is None:
        return None
    return ("극단적 공포" if v < 25 else "공포" if v < 45 else "중립" if v <= 55
            else "탐욕" if v <= 75 else "극단적 탐욕")


def kr_fear_greed() -> dict:
    """KOSPI 기반 자체 산출 공포·탐욕 지수 (5개 구성요소의 1년 백분위 평균)."""
    d = yahoo(["^KS11", "GC=F", "KRW=X"])
    k = d["^KS11"]
    gold_krw = (d["GC=F"] * d["KRW=X"]).dropna()
    comp = pd.DataFrame(index=k.index)
    comp["모멘텀"] = k / k.rolling(125).mean() - 1
    hi, lo = k.rolling(252, min_periods=120).max(), k.rolling(252, min_periods=120).min()
    comp["주가강도"] = (k - lo) / (hi - lo)
    comp["시장폭"] = (k.diff() > 0).rolling(20).mean()
    comp["변동성"] = -k.pct_change().rolling(20).std()
    g = gold_krw.reindex(k.index).ffill()
    comp["안전자산"] = k.pct_change(20) - g.pct_change(20)
    pct = comp.rolling(252, min_periods=120).apply(lambda x: (x[:-1] < x[-1]).mean() * 100, raw=True)
    idx = pct.mean(axis=1).dropna()
    last = idx.index[-1]

    def at(delta):
        v = _asof(idx, last - delta)
        return r2(v, 0)

    return {
        "name": "한국 공포·탐욕 (자체 산출)",
        "note": "KOSPI 기반 5개 요소의 1년 백분위 평균. 외부 지수와 수치가 다를 수 있음",
        "now": r2(idx.iloc[-1], 0), "prev": r2(idx.iloc[-2], 0),
        "w1": at(pd.Timedelta(days=7)), "m1": at(pd.DateOffset(months=1)), "y1": at(pd.DateOffset(years=1)),
        "label": label_fg(idx.iloc[-1]),
        "components": [{"name": c, "value": r2(pct[c].dropna().iloc[-1], 0)} for c in pct.columns
                       if len(pct[c].dropna())],
        "series": series_points(idx, 370, 0),
    }


def build_sentiment() -> list:
    out = []
    try:
        v = yahoo(["^VIX"])["^VIX"]
        last = v.index[-1]
        out.append({"name": "VIX", "note": "S&P 500 변동성 지수 (20 이상 경계, 30 이상 공포)",
                    "now": r2(v.iloc[-1]), "prev": r2(v.iloc[-2]),
                    "w1": r2(_asof(v, last - pd.Timedelta(days=7))),
                    "m1": r2(_asof(v, last - pd.DateOffset(months=1))),
                    "y1": r2(_asof(v, last - pd.DateOffset(years=1))),
                    "label": "공포" if v.iloc[-1] >= 30 else "경계" if v.iloc[-1] >= 20 else "안정",
                    "scale": "vix", "series": series_points(v, 370, 2)})
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"VIX: {e}")
    try:
        start = (TODAY - timedelta(days=400)).isoformat()
        js = get(f"https://production.dataviz.cnn.io/index/fearandgreed/graphdata/{start}",
                 headers={"Referer": "https://edition.cnn.com/", "Origin": "https://edition.cnn.com"}).json()
        fg = js["fear_and_greed"]
        hist = js.get("fear_and_greed_historical", {}).get("data", [])
        ser = [[datetime.fromtimestamp(p["x"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d"), r2(p["y"], 0)] for p in hist]
        out.append({"name": "CNN 공포·탐욕 (미국)", "note": "CNN Business Fear & Greed Index",
                    "now": r2(fg["score"], 0), "prev": r2(fg.get("previous_close"), 0),
                    "w1": r2(fg.get("previous_1_week"), 0), "m1": r2(fg.get("previous_1_month"), 0),
                    "y1": r2(fg.get("previous_1_year"), 0), "label": label_fg(fg["score"]), "series": ser})
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"CNN F&G: {e}")
    try:
        out.append(kr_fear_greed())
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"한국 F&G: {e}")
    try:
        js = get("https://api.alternative.me/fng/?limit=400").json()["data"]
        vals = [int(d["value"]) for d in js]
        ser = [[datetime.fromtimestamp(int(d["timestamp"]), tz=timezone.utc).strftime("%Y-%m-%d"), int(d["value"])]
               for d in reversed(js)]
        pick = lambda i: vals[i] if len(vals) > i else None  # noqa: E731
        out.append({"name": "크립토 공포·탐욕", "note": "alternative.me Crypto Fear & Greed",
                    "now": vals[0], "prev": pick(1), "w1": pick(7), "m1": pick(30), "y1": pick(365),
                    "label": label_fg(vals[0]), "series": ser})
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"크립토 F&G: {e}")
    return out


# ── 주요 일정 ────────────────────────────────────────────────
FF_KO = {
    "CPI": "소비자물가(CPI)", "Core CPI": "근원 CPI", "PPI": "생산자물가(PPI)", "Core PPI": "근원 PPI",
    "Retail Sales": "소매판매", "Core Retail Sales": "근원 소매판매", "Unemployment Claims": "신규 실업수당 청구",
    "Non-Farm Employment Change": "비농업 고용", "Unemployment Rate": "실업률",
    "Average Hourly Earnings": "시간당 평균임금", "Federal Funds Rate": "FOMC 기준금리 결정",
    "FOMC Statement": "FOMC 성명", "FOMC Press Conference": "FOMC 기자회견", "FOMC Meeting Minutes": "FOMC 의사록",
    "Core PCE Price Index": "근원 PCE 물가", "GDP": "GDP", "Advance GDP": "GDP 속보치",
    "Prelim UoM Consumer Sentiment": "미시간대 소비심리(예비)", "Revised UoM Consumer Sentiment": "미시간대 소비심리(확정)",
    "ISM Manufacturing PMI": "ISM 제조업 PMI", "ISM Services PMI": "ISM 서비스업 PMI",
    "JOLTS Job Openings": "JOLTS 구인", "ADP Non-Farm Employment Change": "ADP 고용",
    "BOJ Policy Rate": "일본은행 금리 결정", "Main Refinancing Rate": "ECB 금리 결정",
    "Industrial Production": "산업생산", "Building Permits": "건축허가", "Housing Starts": "주택착공",
    "Durable Goods Orders": "내구재 주문", "Trade Balance": "무역수지",
}
COUNTRY_KO = {"USD": "미국", "EUR": "유로", "JPY": "일본", "CNY": "중국", "GBP": "영국", "KRW": "한국"}


def ff_events() -> list:
    events = []
    for wk in ("thisweek", "nextweek"):
        try:
            js = get(f"https://nfs.faireconomy.media/ff_calendar_{wk}.json").json()
        except Exception as e:  # noqa: BLE001
            if wk == "thisweek":
                ERRORS.append(f"ForexFactory: {e}")
            continue
        for e in js:
            if e.get("country") not in ("USD", "EUR", "JPY", "CNY"):
                continue
            if e.get("impact") not in ("High",) and e.get("country") != "USD":
                continue
            if e.get("impact") not in ("High", "Medium"):
                continue
            dt = datetime.fromisoformat(e["date"]).astimezone(KST)
            title = e.get("title", "")
            ko = FF_KO.get(re.sub(r"\s+(m/m|y/y|q/q)$", "", title), None)
            events.append({
                "date": dt.strftime("%Y-%m-%d"), "time": dt.strftime("%H:%M"),
                "country": COUNTRY_KO.get(e["country"], e["country"]),
                "title": f"{ko} ({title})" if ko else title,
                "impact": e.get("impact"), "forecast": e.get("forecast") or None,
                "previous": e.get("previous") or None, "actual": e.get("actual") or None,
            })
    return events


def kr_export_dates(start: date, end: date) -> list:
    """관세청 수출입 통계 발표일(통상 1일·11일·21일, 주말이면 다음 평일)."""
    out, d = [], date(start.year, start.month, 1)
    while d <= end:
        for day, title in ((1, "수출입 동향(전월 확정)"), (11, "1~10일 수출입 (관세청)"), (21, "1~20일 수출입 (관세청)")):
            x = date(d.year, d.month, day)
            while x.weekday() >= 5:
                x += timedelta(days=1)
            if start <= x <= end:
                out.append({"date": x.isoformat(), "time": "09:00" if day != 1 else "09:00", "country": "한국",
                            "title": title, "impact": "Medium"})
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def nasdaq_earnings(start: date, days: int = 14) -> list:
    out, fails = [], 0
    for i in range(days):
        d = start + timedelta(days=i)
        if d.weekday() >= 5:
            continue
        if fails >= 2:
            ERRORS.append("나스닥 실적: 연속 실패로 나머지 날짜 건너뜀")
            break
        try:
            js = get(f"https://api.nasdaq.com/api/calendar/earnings?date={d.isoformat()}",
                     headers={"Accept": "application/json"}, timeout=12).json()
            rows = (js.get("data") or {}).get("rows") or []
            fails = 0
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"나스닥 실적 {d}: {e}")
            fails += 1
            continue
        for r in rows:
            try:
                mcap = float(re.sub(r"[^\d.]", "", r.get("marketCap") or "0") or 0)
            except ValueError:
                mcap = 0
            if mcap < C.EARNINGS_MIN_MCAP:
                continue
            t = (r.get("time") or "").lower()
            out.append({"date": d.isoformat(), "symbol": r.get("symbol"), "name": r.get("name"),
                        "mcap": round(mcap / 1e9), "eps": r.get("epsForecast") or None,
                        "lastEps": r.get("lastYearEPS") or None,
                        "when": "장전" if "pre" in t else "장후" if "after" in t else ""})
    out.sort(key=lambda x: (x["date"], -x["mcap"]))
    return out


def build_calendar() -> dict:
    start = TODAY - timedelta(days=TODAY.weekday() + 7)   # 지난주 월요일
    end = start + timedelta(days=20)
    store = {}
    if CAL_STORE.exists():
        try:
            store = json.loads(CAL_STORE.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            store = {}
    for e in ff_events():
        store[f'{e["date"]}|{e["country"]}|{e["title"]}'] = e
    store = {k: v for k, v in store.items() if v["date"] >= (TODAY - timedelta(days=30)).isoformat()}
    CAL_STORE.write_text(json.dumps(store, ensure_ascii=False, indent=0), "utf-8")

    events = [v for v in store.values() if start.isoformat() <= v["date"] <= end.isoformat()]
    events += kr_export_dates(start, end)
    if KR_EVENTS.exists():
        for e in json.loads(KR_EVENTS.read_text("utf-8")):
            if start.isoformat() <= e["date"] <= end.isoformat():
                events.append({"country": "한국", "impact": "High", "time": "", **e})
    events.sort(key=lambda e: (e["date"], e.get("time") or ""))
    return {"start": start.isoformat(), "end": end.isoformat(), "events": events,
            "earnings": nasdaq_earnings(TODAY, 14)}


# ── 경제지표 ────────────────────────────────────────────────
def _macro_row(name, s: pd.Series, kind, rule, unit, src, freq_hint=None):
    s = s.dropna()
    if kind == "yoy":
        per = 4 if freq_hint == "Q" else 12
        v = (s / s.shift(per) - 1) * 100
    elif kind == "mom":
        v = (s / s.shift(1) - 1) * 100
    elif kind == "diff":
        v = s.diff()
    elif kind == "level_k":
        v = s / 1000
    else:
        v = s
    v = v.dropna()
    if kind == "level_k":  # 주간 지표 → 4주 평균과 비교
        cur, prev = v.iloc[-1], v.iloc[-5:-1].mean()
    else:
        cur, prev = v.iloc[-1], v.iloc[-2]
    delta = cur - prev
    eps = 1e-9
    if rule == "neutral" or abs(delta) < eps:
        tag = "중립"
    elif (delta > 0) == (rule == "up_hawk"):
        tag = "금리↑"
    else:
        tag = "금리↓"
    direction = "상승" if delta > 0 else "하락" if delta < 0 else "보합"
    if kind == "diff":
        direction = "증가폭 확대" if delta > 0 else "증가폭 축소"
    base = "4주 평균" if kind == "level_k" else "직전"
    comment = f"{base} {r2(prev)}{unit} → {r2(cur)}{unit} ({direction})"
    if tag == "금리↑":
        comment += ". 물가·경기 강세 신호로 금리 상승 요인"
    elif tag == "금리↓":
        comment += ". 물가 둔화·경기 약화 신호로 금리 하락 요인"
    elif name.endswith("스프레드"):
        comment += ". " + ("장단기 역전 상태" if cur < 0 else "양(+)의 기울기")
    return {"name": name, "date": v.index[-1].strftime("%Y-%m"), "value": r2(cur), "prev": r2(prev),
            "unit": unit, "tag": tag, "comment": comment, "source": src,
            "series": [[d.strftime("%Y-%m-%d"), r2(x)] for d, x in v.tail(36).items()]}


def build_macro() -> list:
    rows = []
    for name, sid, kind, rule, unit in C.US_MACRO:
        try:
            s = fred(sid, "2018-01-01")
            if sid in ("T10YIE", "T10Y2Y"):  # 일간 → 주간 끝값으로 압축
                s = s.resample("W-FRI").last()
            rows.append(_macro_row(name, s, kind, rule, unit, "FRED",
                                   "Q" if sid.startswith("A191") else None))
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"{name}: {e}")
    try:
        s = ecos("901Y009", "M", "0", "201801", TODAY.strftime("%Y%m"))
        rows.append(_macro_row("韓 CPI (전년비)", s, "yoy", "up_hawk", "%", "한국은행 ECOS"))
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"한국 CPI: {e}")
    try:
        js = get("https://api.bcb.gov.br/dados/serie/bcdata.sgs.13522/dados/ultimos/20?formato=json").json()
        s = pd.Series({datetime.strptime(d["data"], "%d/%m/%Y"): float(d["valor"]) for d in js}).sort_index()
        rows.append(_macro_row("브라질 IPCA (12개월)", s, "level", "up_hawk", "%", "브라질 중앙은행"))
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"브라질 IPCA: {e}")
    return rows


# ── 수출 ─────────────────────────────────────────────────────
def customs_item(hs: str, start_ym: str, end_ym: str) -> dict[str, float]:
    key = os.environ.get("DATA_GO_KR_KEY")
    if not key:
        raise RuntimeError("DATA_GO_KR_KEY 미설정")
    url = "https://apis.data.go.kr/1220000/nitemtrade/getNitemtradeList"
    r = requests.get(url, params={"serviceKey": key, "strtYymm": start_ym, "endYymm": end_ym, "hsSgn": hs},
                     headers=UA, timeout=30)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out: dict[str, float] = {}
    for it in root.iter("item"):
        ym = (it.findtext("year") or "").replace(".", "")
        if not re.fullmatch(r"\d{6}", ym):
            continue  # '총계' 행 제외
        val = float(it.findtext("expDlr") or 0)
        out[ym] = out.get(ym, 0) + val
    return out


def build_exports() -> dict:
    end = TODAY.replace(day=1) - timedelta(days=1)
    start = date(end.year - 2, 1, 1)
    s_ym, e_ym = start.strftime("%Y%m"), end.strftime("%Y%m")
    items = []
    total: dict[str, float] = {}
    for name, codes in C.EXPORT_ITEMS:
        agg: dict[str, float] = {}
        try:
            # API는 한 번에 최대 1년 조회 → 연도별로 나눠 요청
            y = start.year
            while y <= end.year:
                a, b = f"{y}01", min(f"{y}12", e_ym)
                for hs in codes:
                    for k, v in customs_item(hs, a, b).items():
                        agg[k] = agg.get(k, 0) + v
                y += 1
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"수출 {name}: {e}")
            if "미설정" in str(e):
                break
            continue
        if not agg:
            continue
        months = sorted(agg)
        last = months[-1]
        prev_y = f"{int(last[:4]) - 1}{last[4:]}"
        cur = agg[last] / 1e6
        yoy = r2((agg[last] / agg[prev_y] - 1) * 100) if agg.get(prev_y) else None
        for k, v in agg.items():
            total[k] = total.get(k, 0) + v
        items.append({"name": name, "hs": ", ".join(codes), "month": f"{last[:4]}-{last[4:]}",
                      "value": r2(cur, 0), "yoy": yoy,
                      "series": [[f"{m[:4]}-{m[4:]}", r2(agg[m] / 1e6, 0)] for m in months[-25:]]})
    items.sort(key=lambda x: -(x["value"] or 0))
    return {"unit": "백만 달러", "items": items,
            "note": "HS 4단위 합산 근사치로, 산업부 MTI 품목 분류 발표치와 다를 수 있음"}


# ── 주요 이슈 (뉴스 클러스터) ───────────────────────────────
def _norm(t: str) -> str:
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)|<[^>]*>", " ", t)
    t = re.sub(r"[^\w가-힣%.]", " ", t)
    return re.sub(r"\s+", " ", t).strip().lower()


def _similar(a: str, b: str) -> bool:
    if SequenceMatcher(None, a, b).ratio() >= 0.55:
        return True
    ta, tb = set(a.split()), set(b.split())
    return bool(ta and tb) and len(ta & tb) / min(len(ta), len(tb)) >= 0.6


def build_news() -> list:
    from urllib.parse import quote

    cats = []
    for cat, q in C.NEWS_QUERIES:
        try:
            url = f"https://news.google.com/rss/search?q={quote(q + ' when:1d')}&hl=ko&gl=KR&ceid=KR:ko"
            root = ET.fromstring(get(url).content)
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"뉴스 {cat}: {e}")
            continue
        arts = []
        for it in root.iter("item"):
            title = it.findtext("title") or ""
            src = it.findtext("source") or ""
            if src and title.endswith(" - " + src):
                title = title[: -len(src) - 3]
            try:
                pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone(KST)
            except Exception:  # noqa: BLE001
                pub = NOW
            arts.append({"title": title, "link": it.findtext("link"), "source": src,
                         "time": pub.strftime("%m/%d %H:%M"), "_n": _norm(title), "_t": pub})
        clusters: list[list[dict]] = []
        for a in arts:
            for cl in clusters:
                if _similar(a["_n"], cl[0]["_n"]):
                    cl.append(a)
                    break
            else:
                clusters.append([a])
        res = []
        for cl in clusters:
            outlets = sorted({a["source"] for a in cl if a["source"]})
            lead = max(cl, key=lambda a: a["_t"])
            res.append({"title": cl[0]["title"], "link": cl[0]["link"], "count": len(cl),
                        "outlets": len(outlets), "sources": outlets[:6], "latest": lead["time"],
                        "related": [{"title": a["title"], "link": a["link"], "source": a["source"]}
                                    for a in cl[1:4]]})
        res.sort(key=lambda c: (-c["outlets"], -c["count"]))
        cats.append({"name": cat, "clusters": res[:6]})
    return cats


def clean(o):
    """JSON에 NaN/inf·numpy 타입이 섞이지 않도록 정리."""
    if hasattr(o, "item") and not isinstance(o, (list, dict, str)):
        try:
            o = o.item()
        except Exception:  # noqa: BLE001
            o = str(o)
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else o
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    return o


# ─────────────────────────────────────────────────────────────
def main() -> None:
    prev = {}
    if OUT.exists():
        try:
            prev = json.loads(OUT.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            prev = {}

    data = {"updated": NOW.strftime("%Y-%m-%dT%H:%M:%S+09:00"), "sample": False}
    # 금리 → 티커바 순서 중요(티커바가 금리 시계열을 씀)
    steps = [("rates", build_rates), ("fx", build_fx), ("assets", build_assets),
             ("ticker", build_ticker_bar), ("sectors", build_sectors), ("sentiment", build_sentiment),
             ("calendar", build_calendar), ("macro", build_macro), ("exports", build_exports),
             ("news", build_news)]
    stale = []
    for key, fn in steps:
        log(f"▶ {key}")
        try:
            val = fn()
            empty = (not val) or (isinstance(val, dict) and not any(val.values()))
            if key == "exports" and isinstance(val, dict) and not val.get("items"):
                empty = True
            if empty and key in prev:
                val = prev[key]
                stale.append(key)
            data[key] = val
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"[{key}] {e}")
            traceback.print_exc()
            if key in prev:
                data[key] = prev[key]
                stale.append(key)
    data["stale"] = stale
    data["errors"] = ERRORS[:80]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(clean(data), ensure_ascii=False, separators=(",", ":"), default=str), "utf-8")
    log(f"완료: {OUT} ({OUT.stat().st_size/1024:.0f} KB), 오류 {len(ERRORS)}건, 이전값 유지 {stale}")
    for e in ERRORS:
        log("  ! " + e)


if __name__ == "__main__":
    main()
