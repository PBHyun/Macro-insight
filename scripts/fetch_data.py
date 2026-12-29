"""Market Monitor 데이터 수집기.

GitHub Actions에서 하루 2회 실행되어 docs/data/market.json 을 갱신합니다.
각 섹션은 독립적으로 수집되며, 한 섹션이 실패하면 직전 값을 그대로 유지합니다.

환경변수(선택):
  ECOS_API_KEY     한국은행 ECOS 인증키 (국고채 금리, 한국 CPI)
  DATA_GO_KR_KEY   공공데이터포털 인증키 (관세청 품목별 수출)
  FRED_API_KEY     FRED 인증키 (경제지표, 다음 발표일 일정, VIX 장기)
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

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).parent))
import config as C  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "data" / "market.json"
CAL_STORE = ROOT / "docs" / "data" / "calendar_store.json"
KR_EVENTS = ROOT / "config" / "kr_events.json"
FG_KR_STORE = ROOT / "docs" / "data" / "fg_kr_store.json"

KST = timezone(timedelta(hours=9))
NOW = datetime.now(KST)
TODAY = NOW.date()
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
ERRORS: list[str] = []
FALLBACKS: list = []   # (12/29) 원래 출처가 실패해 대체 출처로 채운 항목 → item_status 에 '대체 값(fallback)'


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


BR_FIXED = {}

def capture_ntnf(df):
    rows = df.loc[df["mat"] == pd.Timestamp("2037-01-01")].set_index("base").sort_index()
    for key, column in [("yield", "Taxa Compra Manha"), ("price", "PU Compra Manha")]:
        if column in rows:
            s = pd.to_numeric(rows[column], errors="coerce").dropna()
            s = s[(s > 0) & (s.index <= pd.Timestamp(TODAY))]
            if len(s) >= 2:
                BR_FIXED[key] = s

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
        capture_ntnf(df)
        df["gap"] = ((df["mat"] - df["base"]).dt.days / 365.25 - 10).abs()
        pick = df.sort_values("gap").groupby("base").head(1).set_index("base").sort_index()
        return pd.to_numeric(pick["Taxa Compra Manha"], errors="coerce").dropna(), "NTN-F 근사(Tesouro Direto)"
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"브라질 NTN-F: {e} → FRED 월간 장기금리로 대체")
        return fred("IRLTLT01BRM156N", "2020-01-01"), "OECD 장기금리(월간, FRED)"


# ─────────────────────────────────────────────────────────────
# 장기 시계열·시간 변환 공통
# ─────────────────────────────────────────────────────────────
_YL_CACHE: dict[str, pd.Series] = {}


def yahoo_long(tickers: list[str], period: str = "5y", quiet: bool = False) -> dict[str, pd.Series]:
    """야후 종가 장기(기본 5년). 섹터 비교 차트·심리 지수 장기 차트용."""
    import yfinance as yf

    key = lambda t: f"{t}|{period}"  # noqa: E731
    need = [t for t in dict.fromkeys(tickers) if key(t) not in _YL_CACHE]
    for i in range(0, len(need), 60):
        chunk = need[i:i + 60]
        log(f"yahoo {period}: {len(chunk)} tickers")
        try:
            df = yf.download(chunk, period=period, interval="1d", auto_adjust=False,
                             progress=False, group_by="column", threads=True)
        except Exception as e:  # noqa: BLE001
            if not quiet:
                ERRORS.append(f"야후 {period}: {e}")
            continue
        if df is None or df.empty:
            continue
        close = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]].rename(columns={"Close": chunk[0]})
        for t in chunk:
            if t in close.columns:
                s = close[t].dropna()
                if len(s):
                    s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
                    _YL_CACHE[key(t)] = s[~s.index.duplicated(keep="last")]
    miss = [t for t in tickers if key(t) not in _YL_CACHE]
    if miss and not quiet:
        ERRORS.append(f"야후 {period} 데이터 없음: {', '.join(miss[:8])}{' 외' if len(miss) > 8 else ''}")
    return {t: _YL_CACHE[key(t)] for t in tickers if key(t) in _YL_CACHE}


def compress(s: pd.Series, nd: int = 4, daily_days: int = 730, step: int = 1) -> list:
    """차트용 압축: 최근 daily_days 는 일별(step 간격), 그 이전은 주말 종가."""
    s = s.dropna()
    if s.empty:
        return []
    cut = s.index[-1] - pd.Timedelta(days=daily_days)
    old = s[s.index <= cut]
    if len(old):
        old = old.groupby(old.index.to_period("W-FRI")).last()
        old.index = old.index.to_timestamp(how="end").normalize()
    new = s[s.index > cut]
    if step > 1 and len(new) > 2:
        new = pd.concat([new.iloc[:-1:step], new.iloc[-1:]])
    out = pd.concat([old, new]).sort_index()
    out = out[~out.index.duplicated(keep="last")]
    return [[d.strftime("%Y-%m-%d"), r2(v, nd)] for d, v in out.items()]


def _sig(v, n=4):
    """유효숫자 n자리로 반올림(차트용 용량 절약)."""
    if v is None or pd.isna(v) or v == 0:
        return r2(v)
    return round(float(v), max(0, n - 1 - int(math.floor(math.log10(abs(float(v)))))))


def et_to_kst(day: str, hhmm: str) -> datetime:
    """미 동부시간(서머타임 반영) → 한국시간."""
    h, m = map(int, hhmm.split(":"))
    d = date.fromisoformat(day)
    try:
        from zoneinfo import ZoneInfo
        return datetime(d.year, d.month, d.day, h, m, tzinfo=ZoneInfo("America/New_York")).astimezone(KST)
    except Exception:  # noqa: BLE001  tzdata 없을 때: 3월 둘째 일요일 ~ 11월 첫째 일요일
        mar = date(d.year, 3, 8) + timedelta(days=(6 - date(d.year, 3, 8).weekday()) % 7)
        nov = date(d.year, 11, 1) + timedelta(days=(6 - date(d.year, 11, 1).weekday()) % 7)
        off = -4 if mar <= d < nov else -5
        return datetime(d.year, d.month, d.day, h, m, tzinfo=timezone(timedelta(hours=off))).astimezone(KST)


def fnum(x):
    """'0.3%' '215K' '7.20M' '$1.86' → 숫자 (단위 제외)."""
    if x is None:
        return None
    t = re.sub(r"[%$,KMBT<>\s]", "", str(x))
    try:
        return float(t)
    except ValueError:
        return None


_FF: list | None = None


def ff_raw() -> list:
    """ForexFactory 이번 주·다음 주 일정(예상치·이전값·실제값). 한 번만 받아 재사용."""
    global _FF
    if _FF is not None:
        return _FF
    _FF = []
    for wk in ("thisweek", "nextweek"):
        try:
            _FF += get(f"https://nfs.faireconomy.media/ff_calendar_{wk}.json").json()
        except Exception as e:  # noqa: BLE001
            if wk == "thisweek":
                ERRORS.append(f"ForexFactory: {e}")
    return _FF


_REL: list | None = None


def fred_release_dates() -> list:
    """FRED 발표 일정(오늘~45일). [(YYYY-MM-DD, 발표 이름)] — FRED_API_KEY 필요."""
    global _REL
    if _REL is not None:
        return _REL
    _REL = []
    key = os.environ.get("FRED_API_KEY")
    if not key:
        ERRORS.append("FRED_API_KEY 미설정 → 다음 발표일은 ForexFactory 2주치만 표시")
        return _REL
    try:
        off = 0
        while off < 10000:   # 한 번에 최대 1000건 → 주간·일간 발표가 많아 여러 쪽으로 나눠 받음
            js = get("https://api.stlouisfed.org/fred/releases/dates",
                     params={"api_key": key, "file_type": "json", "limit": 1000, "offset": off, "sort_order": "asc",
                             "realtime_start": (TODAY - timedelta(days=7)).isoformat(),
                             "realtime_end": (TODAY + timedelta(days=45)).isoformat(),
                             "include_release_dates_with_no_data": "true"}).json()
            rows = js.get("release_dates", [])
            _REL += [(x["date"], x.get("release_name", "")) for x in rows]
            if len(rows) < 1000:
                break
            off += 1000
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"FRED 발표 일정: {e}")
    return _REL


# ─────────────────────────────────────────────────────────────
# 섹션 빌더
# ─────────────────────────────────────────────────────────────
RATE_SERIES: dict[str, pd.Series] = {}



def korea_liquidity(previous):
    """Amounts in KRW trillions. Preserve stocks separately from issuance flows."""
    from urllib.parse import unquote
    result = {}
    for name, code in (("bank", "BCB8"), ("cdStock", "BCB4"), ("bankStock", "BCB7")):
        try:
            series = ecos("104Y013", "M", code, (TODAY-timedelta(days=1160)).strftime("%Y%m"),
                          TODAY.strftime("%Y%m")).dropna().sort_index()
            points = [[d.strftime("%Y-%m"), round(float(v)/1000, 6)] for d, v in series.items()
                      if d.strftime("%Y-%m") < TODAY.strftime("%Y-%m") and math.isfinite(v)]
            if not points or (previous.get(name) and previous[name]["series"][-1][0] > points[-1][0]):
                raise ValueError("Empty or older data")
            result[name] = {"series": points, "fallback": False}
        except Exception:
            if previous.get(name):
                result[name] = {**previous[name], "fallback": True}
            ERRORS.append("국내 유동성 "+code+": ECOS")
    prior = dict(previous.get("retail", {}).get("series", []))
    try:
        key = unquote(os.environ["DATA_GO_KR_KEY"])
        url = ("https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService/"
               "getSecuritiesMarketTotalCapitalInfo")
        rows = get(url, params={"serviceKey": key, "numOfRows": 500, "pageNo": 1,
                   "resultType": "json", "beginBasDt": (TODAY-timedelta(days=395)).strftime("%Y%m%d")},
                   timeout=25).json()["response"]["body"]["items"]["item"]
        fresh = {}
        for row in rows:
            d = datetime.strptime(row["basDt"], "%Y%m%d").date()
            val = row.get("toCstRpchCndBndSlgBal")
            if val and d <= TODAY:
                v = float(str(val).replace(",", "")) / 1e12
                if math.isfinite(v) and v > 0:
                    fresh[d.isoformat()] = round(v, 6)
        if not fresh or (prior and max(fresh) < max(prior)):
            raise ValueError("Empty or older data")
        result["retail"] = {"series": sorted({**prior, **fresh}.items())[-270:], "fallback": False}
    except Exception:
        if prior:
            result["retail"] = {**previous["retail"], "fallback": True}
        ERRORS.append("대고객 RP: KOFIA")
    return result


def build_conditions(previous):
    """Keep individual observations dated, with explicit per-series fallback."""
    start = (TODAY - timedelta(days=500)).isoformat()
    cache = {}
    def kr(code, table="817Y002"):
        return ecos(table, "D", code, start.replace("-", ""), TODAY.strftime("%Y%m%d"))
    def credit():
        names = ecos_item_codes("817Y002")
        code = next(v for k, v in names.items() if "회사채" in k and "3년" in k and "AA-" in k)
        return (kr(code) - kr(names["국고채(3년)"])).dropna() * 100
    # ECOS 817Y002 daily annual percentage rates. Keep dates for same-day spreads.
    funding_rates = {
        "KRKOFR": "010901000", "KRCP91": "010503000", "KRCD91": "010502000",
        "KRMSB91": "010400000", "KRKORIBOR12": "010152000", "KRMSB1Y": "010400001",
    }
    codes = [*funding_rates, "WRESBAL", "KRBASE", "DFEDTARL", "DFEDTARU", "DGS3MO", "DGS2", "DFII10", "T10Y2Y", "T10Y3M", "KRCREDIT", "NFCI"]
    for code in codes:
        try:
            if code in funding_rates:
                series = kr(funding_rates[code])
            elif code == "KRBASE":
                series = kr("0101000", "722Y001")
            elif code == "KRCREDIT":
                series = credit()
            else:
                series = fred(code, start)
                if code in ("T10Y2Y", "T10Y3M"):
                    series = series * 100
            series = series.dropna().sort_index()
            series = series[series.index <= pd.Timestamp(TODAY)]
            if len(series) < 2:
                raise ValueError("insufficient data")
            cache[code] = {"series": series_points(series, nd=4), "fallback": False}
        except Exception as exc:
            ERRORS.append(f"{code}: {type(exc).__name__}")
            if previous.get(code, {}).get("series"):
                cache[code] = {**previous[code], "fallback": True}
    return cache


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


def _kr_etf_name(code: str) -> str | None:
    try:
        js = get(f"https://m.stock.naver.com/api/stock/{code}/basic", timeout=10).json()
        return js.get("stockName") or js.get("itemName")
    except Exception:  # noqa: BLE001
        return None


def _px_stats(s: pd.Series) -> dict:
    """보유종목 주가 요약: 최근가, 1주·1개월·3개월·1년 수익률(%), 1년 차트(이틀 간격)."""
    st = stats(s) or {}
    s1 = s[s.index >= s.index[-1] - pd.Timedelta(days=366)]
    pts = pd.concat([s1.iloc[:-1:2], s1.iloc[-1:]]) if len(s1) > 2 else s1
    return {"last": st.get("value"), "d1": st.get("d1"), "w1": st.get("w1"), "m1": st.get("m1"), "m3": st.get("m3"),
            "y1": st.get("y1"), "date": st.get("date"), "s": [[d.strftime("%Y-%m-%d"), _sig(v)] for d, v in pts.items()]}


def build_sectors() -> dict:
    px: dict[str, dict] = {}

    def block(rows, bench, holder, kr):
        tick = [t for t, _ in rows]
        long = yahoo_long(tick, "5y")
        items = []
        for t, name in rows:
            s = long.get(t)
            if s is None or len(s) < 30:
                continue
            st = stats(s)
            if not st:
                continue
            code = t.replace(".KS", "")
            items.append({"ticker": code, "name": name, "pname": _kr_etf_name(code) if kr else None, **st,
                          "s": [[d, _sig(v)] for d, v in compress(s, 4, 400, 2)],
                          "daily": [[d.strftime("%Y-%m-%d"), round(float(v), 4)] for d, v in s.dropna().sort_index().tail(260).items()],
                          "holdings": holder(t) if t != bench else []})
        b = next((x for x in items if x["ticker"] == bench.replace(".KS", "")), None)
        for it in items:
            it["rel"] = {k: r2(it[k] - b[k]) if (b and it.get(k) is not None and b.get(k) is not None) else None
                         for k in ("d1", "w1", "m1", "m3", "m6", "y1", "ytd")}
        asof = max((x["date"] for x in items), default=None)
        return {"bench": bench.replace(".KS", ""), "asof": asof, "items": items}

    us = block(C.US_SECTORS, "SPY", us_holdings, False)
    kr = block([(f"{c}.KS", n) for c, n in C.KR_SECTORS], "069500.KS", lambda t: kr_holdings(t.replace(".KS", "")), True)
    # 보유종목 주가 (중복 제거, 한 번에 받기)
    us_syms = sorted({h["symbol"] for it in us["items"] for h in it.get("holdings", []) if h.get("symbol")})
    kr_codes = sorted({str(h["symbol"]) for it in kr["items"] for h in it.get("holdings", [])
                       if re.fullmatch(r"\d{6}", str(h.get("symbol") or ""))})
    got = yahoo_long(us_syms, "2y", quiet=True)
    for sym, s in got.items():
        px[sym] = _px_stats(s)
    ks = yahoo_long([c + ".KS" for c in kr_codes], "2y", quiet=True)
    miss = [c for c in kr_codes if c + ".KS" not in ks]
    kq = yahoo_long([c + ".KQ" for c in miss], "2y", quiet=True) if miss else {}
    for c in kr_codes:
        s = ks.get(c + ".KS")
        if s is None:
            s = kq.get(c + ".KQ")
        if s is not None and len(s) > 30:
            px[c] = _px_stats(s)
    nf = [x for x in us_syms + kr_codes if x not in px]
    if nf:
        ERRORS.append(f"보유종목 주가 없음 {len(nf)}건: {', '.join(nf[:8])}")
    return {"us": us, "kr": kr, "px": px}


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


def _fg_pack(s: pd.Series, name: str, note: str, src: str, **extra) -> dict:
    s = s.dropna()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    last = s.index[-1]
    at = lambda dl: r2(_asof(s, last - dl), 0)  # noqa: E731
    return {"name": name, "note": note, "src": src, "date": last.strftime("%Y-%m-%d"),
            "now": r2(s.iloc[-1], 0), "prev": r2(s.iloc[-2], 0) if len(s) > 1 else None,
            "w1": at(pd.Timedelta(days=7)), "m1": at(pd.DateOffset(months=1)), "y1": at(pd.DateOffset(years=1)),
            "label": label_fg(s.iloc[-1]), "series": compress(s, 0, 400, 1), **extra}


KR_FG_NAMES = {"momentum": "모멘텀", "strength": "주가강도", "price_strength": "주가강도", "breadth": "시장폭",
               "volatility": "변동성", "safe_haven": "안전자산", "safehaven": "안전자산", "put_call": "풋/콜",
               "junk_bond": "신용", "foreign": "외국인"}


def _stockhub_kr() -> dict:
    hdr = {"Referer": "https://stockhub.kr/fear-greed", "Accept": "application/json"}
    cur = get("https://stockhub.kr/api/fear-greed", params={"market": "kr"}, headers=hdr).json()
    hist = get("https://stockhub.kr/api/fear-greed/history", headers=hdr).json().get("data", [])
    pts = {pd.Timestamp(x["date"][:10]): float(x["kr"]) for x in hist if x.get("kr") is not None}
    if cur.get("score") is not None:
        pts[pd.Timestamp(str(cur.get("timestamp") or TODAY.isoformat())[:10])] = float(cur["score"])
    # StockHub 이력은 최근 30일 정도만 주므로 매 실행 값을 따로 쌓아 장기 차트를 만듦
    store = {}
    if FG_KR_STORE.exists():
        try:
            store = json.loads(FG_KR_STORE.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            store = {}
    for d, v in pts.items():
        store[d.strftime("%Y-%m-%d")] = round(v, 1)
    FG_KR_STORE.write_text(json.dumps(dict(sorted(store.items())), separators=(",", ":")), "utf-8")
    s = pd.Series({pd.Timestamp(k): float(v) for k, v in store.items()}).sort_index()
    if len(s) < 5:
        raise RuntimeError("StockHub 이력 부족")
    comps = []
    ind = cur.get("indicators") or {}
    items = ind.items() if isinstance(ind, dict) else [(x.get("name") or x.get("key"), x) for x in ind if isinstance(x, dict)]
    for k, v in items:
        val = v.get("score", v.get("value")) if isinstance(v, dict) else v
        if isinstance(val, (int, float)):
            comps.append({"name": KR_FG_NAMES.get(str(k).lower(), str(k)), "value": r2(val, 0)})
    return _fg_pack(s, "韓 공포·탐욕 지수", f"StockHub 한국 공포탐욕지수 (이력 {s.index[0]:%y.%m.%d}~ 누적 중)" if len(s) < 400 else "StockHub 한국 공포탐욕지수", "StockHub", components=comps)


def kr_fear_greed() -> dict:
    """KOSPI 기반 자체 산출 공포·탐욕 지수 (5개 구성요소의 1년 백분위 평균)."""
    d = yahoo_long(["^KS11", "GC=F", "KRW=X"], "5y")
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
    return _fg_pack(idx, "韓 공포·탐욕 지수", "KOSPI 기반 5개 요소의 1년 백분위 평균(자체 산출). 외부 지수와 수치가 다를 수 있음", "자체 산출",
                    components=[{"name": c, "value": r2(pct[c].dropna().iloc[-1], 0)} for c in pct.columns if len(pct[c].dropna())])


def build_sentiment() -> list:
    out = []
    try:
        v = None
        if os.environ.get("FRED_API_KEY"):
            try:
                v = fred("VIXCLS", f"{TODAY.year - 11}-01-01")
            except Exception:  # noqa: BLE001
                v = None
        yv = yahoo_long(["^VIX"], "10y").get("^VIX")
        if v is None or len(v) < 100:
            v = yv
        elif yv is not None and len(yv):
            v = v.combine_first(yv)   # FRED는 하루 늦게 올라오므로 야후 최신값으로 보충
        st = stats(v)
        out.append({"key": "VIX", "name": "VIX 변동성 지수", "note": "S&P 500 옵션 기반 30일 예상 변동성 (20 이상 경계, 30 이상 공포)",
                    "src": "CBOE(FRED·Yahoo)", "scale": "vix", "date": st["date"],
                    "now": r2(v.iloc[-1]), "prev": r2(v.iloc[-2]),
                    "w1": r2(_asof(v, v.index[-1] - pd.Timedelta(days=7))),
                    "m1": r2(_asof(v, v.index[-1] - pd.DateOffset(months=1))),
                    "y1": r2(_asof(v, v.index[-1] - pd.DateOffset(years=1))),
                    "chg": {k: st.get(k) for k in ("d1", "m1", "y1", "ytd")},
                    "label": "공포" if v.iloc[-1] >= 30 else "경계" if v.iloc[-1] >= 20 else "안정",
                    "series": compress(v, 2, 400, 1)})
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"VIX: {e}")
    try:
        js = get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata/2020-07-14",
                 headers={"Referer": "https://edition.cnn.com/", "Origin": "https://edition.cnn.com"}).json()
        fg = js["fear_and_greed"]
        hist = js.get("fear_and_greed_historical", {}).get("data", [])
        s = pd.Series({pd.Timestamp(datetime.fromtimestamp(p["x"] / 1000, tz=timezone.utc).date()): float(p["y"]) for p in hist})
        if fg.get("timestamp"):
            s.loc[pd.Timestamp(str(fg["timestamp"])[:10])] = float(fg["score"])
        it = _fg_pack(s.sort_index(), "美 공포·탐욕 지수", "CNN Fear & Greed", "CNN")
        for k, f in (("prev", "previous_close"), ("w1", "previous_1_week"), ("m1", "previous_1_month"), ("y1", "previous_1_year")):
            if fg.get(f) is not None:
                it[k] = r2(fg[f], 0)
        out.append(it)
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"CNN F&G: {e}")
    try:
        out.append(_stockhub_kr())
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"StockHub 한국 F&G: {e} → 자체 산출로 대체")
        try:
            out.append(kr_fear_greed())
        except Exception as e2:  # noqa: BLE001
            ERRORS.append(f"한국 F&G: {e2}")
    try:
        js = get("https://api.alternative.me/fng/?limit=0&format=json").json()["data"]
        s = pd.Series({pd.Timestamp(datetime.fromtimestamp(int(d["timestamp"]), tz=timezone.utc).date()): float(d["value"]) for d in js})
        out.append(_fg_pack(s.sort_index(), "비트코인 공포·탐욕 지수", "alternative.me Crypto Fear & Greed", "alternative.me"))
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"크립토 F&G: {e}")
    return out


# ── 주요 일정 ────────────────────────────────────────────────
COUNTRY_KO = {"USD": "미국", "EUR": "유로", "JPY": "일본", "CNY": "중국", "GBP": "영국", "KRW": "한국"}
# ForexFactory 제목 → (묶음, 행 이름). 같은 날 같은 묶음은 일정 하나로 합침
FF_GROUP = {
    "CPI m/m": ("CPI", "CPI 전월비"), "CPI y/y": ("CPI", "CPI 전년비"),
    "Core CPI m/m": ("CPI", "근원 CPI 전월비"), "Core CPI y/y": ("CPI", "근원 CPI 전년비"),
    "PPI m/m": ("PPI", "PPI 전월비"), "PPI y/y": ("PPI", "PPI 전년비"), "Core PPI m/m": ("PPI", "근원 PPI 전월비"),
    "Non-Farm Employment Change": ("NFP", "비농업 고용(천명)"), "Unemployment Rate": ("NFP", "실업률"),
    "Average Hourly Earnings m/m": ("NFP", "시간당 임금 전월비"), "Average Hourly Earnings y/y": ("NFP", "시간당 임금 전년비"),
    "Core PCE Price Index m/m": ("PCE", "근원 PCE 전월비"), "Core PCE Price Index y/y": ("PCE", "근원 PCE 전년비"),
    "Personal Spending m/m": ("PCE", "개인소비 전월비"), "Personal Income m/m": ("PCE", "개인소득 전월비"),
    "Advance GDP q/q": ("GDP", "GDP 속보치(연율)"), "Prelim GDP q/q": ("GDP", "GDP 잠정치(연율)"), "Final GDP q/q": ("GDP", "GDP 확정치(연율)"),
    "Retail Sales m/m": ("RETAIL", "소매판매 전월비"), "Core Retail Sales m/m": ("RETAIL", "근원 소매판매 전월비"),
    "Unemployment Claims": ("CLAIMS", "신규 실업수당 청구"), "JOLTS Job Openings": ("JOLTS", "JOLTS 구인건수"),
    "ISM Manufacturing PMI": ("ISMM", "ISM 제조업 PMI"), "ISM Services PMI": ("ISMS", "ISM 서비스업 PMI"),
    "Prelim UoM Consumer Sentiment": ("UOM", "미시간대 소비심리(예비)"), "Revised UoM Consumer Sentiment": ("UOM", "미시간대 소비심리(확정)"),
    "Prelim UoM Inflation Expectations": ("UOM", "1년 기대인플레(예비)"),
    "Industrial Production m/m": ("IP", "산업생산 전월비"), "ADP Non-Farm Employment Change": ("ADP", "ADP 민간고용(천명)"),
    "Federal Funds Rate": ("FOMC", "기준금리(상단)"), "FOMC Statement": ("FOMC", "성명서"),
    "FOMC Economic Projections": ("FOMC", "경제전망(점도표)"), "FOMC Press Conference": ("FOMC", "의장 기자회견"),
    "FOMC Meeting Minutes": ("FOMCMIN", "FOMC 의사록"),
}
GROUP_INFO = {  # 묶음 → (일정 이름, 중요도 3/2/1, 경제지표 탭 key)
    "CPI": ("소비자물가(CPI)", 3, "US_CPI"), "PPI": ("생산자물가(PPI)", 3, "US_PPI"),
    "NFP": ("고용보고서(비농업고용·실업률)", 3, "US_NFP"), "PCE": ("PCE 물가·개인소비", 3, "US_CPCE"),
    "GDP": ("실질 GDP", 3, "US_GDP"), "RETAIL": ("소매판매", 3, "US_RS"), "CLAIMS": ("신규 실업수당 청구", 2, "US_CLAIMS"),
    "JOLTS": ("JOLTS 구인건수", 2, "US_JOLTS"), "ISMM": ("ISM 제조업 PMI", 3, None), "ISMS": ("ISM 서비스업 PMI", 3, None),
    "UOM": ("미시간대 소비심리", 2, "US_UMC"), "IP": ("산업생산", 2, "US_IP"), "ADP": ("ADP 민간고용", 2, None),
    "FOMC": ("FOMC 기준금리 결정", 3, None), "FOMCMIN": ("FOMC 의사록", 2, None),
}
FRED_GROUP = [  # FRED 발표 이름(일부) → (묶음, 미 동부시간)
    ("Consumer Price Index", "CPI", "08:30"), ("Producer Price Index", "PPI", "08:30"),
    ("Employment Situation", "NFP", "08:30"), ("Personal Income and Outlays", "PCE", "08:30"),
    ("Gross Domestic Product", "GDP", "08:30"), ("Advance Monthly Sales for Retail", "RETAIL", "08:30"),
    ("Unemployment Insurance Weekly Claims", "CLAIMS", "08:30"), ("Job Openings and Labor Turnover", "JOLTS", "10:00"),
    ("Industrial Production", "IP", "09:15"), ("Surveys of Consumers", "UOM", "10:00"),
]
OTHER_KO = {"BOJ Policy Rate": "일본은행 금리 결정", "Main Refinancing Rate": "ECB 금리 결정",
            "ECB Press Conference": "ECB 기자회견", "BOJ Press Conference": "일본은행 기자회견",
            "Monetary Policy Statement": "통화정책 성명", "CPI y/y": "소비자물가 전년비", "GDP q/y": "GDP 전년비",
            "Manufacturing PMI": "제조업 PMI", "Caixin Manufacturing PMI": "차이신 제조업 PMI", "Trade Balance": "무역수지"}


def _ff_store() -> list:
    """ForexFactory 일정을 30일 보관(지나간 발표의 실제값을 계속 보여주기 위함)."""
    store = {}
    if CAL_STORE.exists():
        try:
            store = json.loads(CAL_STORE.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            store = {}
    for e in ff_raw():
        k = f'{e.get("date")}|{e.get("country")}|{e.get("title")}'
        store[k] = {x: e.get(x) for x in ("date", "country", "title", "impact", "forecast", "previous", "actual")}
    cut = (TODAY - timedelta(days=30)).isoformat()
    store = {k: v for k, v in store.items() if "T" in str(v.get("date", "")) and str(v.get("date", ""))[:10] >= cut}
    CAL_STORE.write_text(json.dumps(store, ensure_ascii=False, indent=0), "utf-8")
    return list(store.values())


def kr_export_dates(start: date, end: date) -> list:
    """관세청 수출입 통계 발표일(통상 1일·11일·21일, 주말이면 다음 평일)."""
    out, d = [], date(start.year, start.month, 1)
    while d <= end:
        for day, title in ((1, "월간 수출입 동향 (산업부)"), (11, "1~10일 수출입 (관세청 잠정)"), (21, "1~20일 수출입 (관세청 잠정)")):
            x = date(d.year, d.month, day)
            while x.weekday() >= 5:
                x += timedelta(days=1)
            if start <= x <= end:
                out.append({"date": x.isoformat(), "time": "09:00", "country": "한국", "title": title,
                            "imp": 2, "kind": "macro", "mkey": "EXPORTS"})
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def nasdaq_earnings(start: date, days: int) -> list:
    """Nasdaq 실적 발표 일정(시가총액 하한 이상, EPS 컨센서스 포함)."""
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
                     headers={"Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com",
                              "Referer": "https://www.nasdaq.com/"}, timeout=15).json()
            rows = (js.get("data") or {}).get("rows") or []
            fails = 0
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"나스닥 실적 {d}: {e}")
            fails += 1
            continue
        for r in rows:
            mcap = fnum(r.get("marketCap")) or 0
            sym = (r.get("symbol") or "").strip()
            if mcap < C.EARNINGS_MIN_MCAP or not sym or "." in sym:
                continue
            t = (r.get("time") or "").lower()
            out.append({"date": d.isoformat(), "symbol": sym, "name": r.get("name"), "mcap": round(mcap / 1e9),
                        "eps": r.get("epsForecast") or None, "lastEps": r.get("lastYearEPS") or None,
                        "nEst": r.get("noOfEsts") or None, "fq": r.get("fiscalQuarterEnding") or None,
                        "when": "장전" if "pre" in t else "장후" if "after" in t else ""})
    if fails or not out:
        # (12/29) api.nasdaq.com 이 GitHub 서버에 응답하지 않아(12/21~ 시간 초과) 실적 일정이 통째로 비던 문제 → 야후 실적 캘린더로 대체
        try:
            yo = yahoo_earnings(start, days)
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"야후 실적(대체): {e}")
            yo = []
        if yo:
            have = {(x["date"], x["symbol"]) for x in out}
            out += [x for x in yo if (x["date"], x["symbol"]) not in have]
            ERRORS[:] = [e for e in ERRORS if not e.startswith("나스닥 실적")]
            FALLBACKS.append("나스닥 실적")
            print(f"  · 나스닥 실적 실패 → 야후 실적 캘린더로 {len(yo)}건 대체", flush=True)
    out.sort(key=lambda x: (x["date"], -x["mcap"]))
    return out


def yahoo_earnings(start: date, days: int) -> list:
    """대체 출처: 야후 실적 캘린더(yfinance Calendars). nasdaq_earnings 와 같은 모양으로 돌려줌.
    야후에는 전년 동기 EPS·애널리스트 수가 없어 None."""
    import yfinance as yf
    if not hasattr(yf, "Calendars"):
        raise RuntimeError(f"yfinance {getattr(yf, '__version__', '?')} 에 Calendars 없음")
    end = start + timedelta(days=max(days, 1))
    cal = yf.Calendars(start=start.isoformat(), end=end.isoformat())
    frames, off = [], 0
    while off < 500:
        df = cal.get_earnings_calendar(market_cap=C.EARNINGS_MIN_MCAP, filter_most_active=False,
                                       limit=100, offset=off, force=True)
        if df is None or df.empty:
            break
        frames.append(df)
        if len(df) < 100:
            break
        off += 100
    if not frames:
        return []
    import pandas as pd
    df = pd.concat(frames)
    df = df.sort_values("Marketcap", ascending=False) if "Marketcap" in df.columns else df
    out, seen = [], set()
    for sym, r in df.iterrows():
        sym = str(sym or "").strip()
        mcap = fnum(r.get("Marketcap")) or 0
        if mcap < C.EARNINGS_MIN_MCAP or not sym or "." in sym:
            continue
        ts = pd.Timestamp(r.get("Event Start Date"))
        if pd.isna(ts):
            continue
        if ts.tzinfo is not None:
            ts = ts.tz_convert("America/New_York")
        d = ts.date()
        if not (start <= d <= end) or (d.isoformat(), sym) in seen:
            continue
        seen.add((d.isoformat(), sym))
        t = str(r.get("Timing") or "").upper()
        eps = fnum(r.get("EPS Estimate"))
        if eps is not None and math.isnan(eps):
            eps = None
        co = re.sub(r"\W+", "", str(r.get("Company") or sym)).lower()
        if (d.isoformat(), co) in seen:      # 같은 회사의 OTC 중복 티커(SVNDY·SVNDF 등)는 하나만
            continue
        seen.add((d.isoformat(), co))
        fq = re.search(r"Q[1-4]\s*\d{4}", str(r.get("Event Name") or ""))
        out.append({"date": d.isoformat(), "symbol": sym, "name": r.get("Company") or sym, "mcap": round(mcap / 1e9),
                    "eps": f"${eps:.2f}" if eps is not None else None, "lastEps": None, "nEst": None,
                    "fq": fq.group(0) if fq else None,
                    "when": "장전" if t == "BMO" else "장후" if t == "AMC" else ""})
    return out


def kind_earnings(start: date, end: date) -> list:
    """KRX KIND 기업설명회(IR) 일정 중 '실적' 발표 (코스피 1·코스닥 2)."""
    out = []
    for mk in ("1", "2"):
        try:
            r = requests.post("https://kind.krx.co.kr/corpgeneral/irschedule.do", timeout=40,
                              headers={**UA, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                                       "X-Requested-With": "XMLHttpRequest",
                                       "Referer": "https://kind.krx.co.kr/corpgeneral/irschedule.do?method=searchIRScheduleMain"},
                              data={"method": "searchIRScheduleSub", "forward": "searchirschedule_sub", "currentPageSize": "3000",
                                    "pageIndex": "1", "orderMode": "4", "orderStat": "A", "marketType": mk,
                                    "fromDate": start.isoformat(), "toDate": end.isoformat(),
                                    "searchFromDate": start.isoformat(), "searchToDate": end.isoformat()})
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"KIND 실적 일정({'코스피' if mk == '1' else '코스닥'}): {e}")
            continue
        html = r.content.decode("utf-8", "replace")
        txt = lambda h: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", h)).strip()  # noqa: E731
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
            if len(tds) < 6:
                continue
            m = re.search(r"companysummary_open\('(\w+)'\)", tr)
            title = txt(tds[2])
            ds = re.search(r"\d{4}-\d{2}-\d{2}", txt(tds[4]) + " " + txt(tds[0]))
            if not m or "실적" not in title or not ds:
                continue
            code = m.group(1)
            code = code + "0" if len(code) == 5 else code
            tm = txt(tds[5])
            out.append({"date": ds.group(0), "code": code, "corp": txt(tds[1]), "title": title, "mk": mk,
                        "time": tm if re.match(r"\d{1,2}:\d{2}", tm) else ""})
    seen, uniq = set(), []
    for x in out:
        if (x["corp"], x["date"]) not in seen:
            seen.add((x["corp"], x["date"]))
            uniq.append(x)
    return uniq


def build_calendar() -> dict:
    start = TODAY - timedelta(days=TODAY.weekday())   # 이번 주 월요일
    end = start + timedelta(days=20)                   # 3주
    s_iso, e_iso = start.isoformat(), end.isoformat()
    ev: list[dict] = []
    groups: dict[tuple, dict] = {}
    for e in _ff_store():
        try:
            t = datetime.fromisoformat(e["date"]).astimezone(KST)
        except Exception:  # noqa: BLE001
            continue
        if not (s_iso <= t.date().isoformat() <= e_iso):
            continue
        cty, title, imp = e.get("country"), e.get("title", ""), e.get("impact")
        if cty == "USD" and title in FF_GROUP:
            g, row = FF_GROUP[title]
            gk = (t.date().isoformat(), g)
            gi = groups.setdefault(gk, {"t": t, "rows": [], "imp": imp})
            gi["t"] = min(gi["t"], t)
            gi["rows"].append([row, e.get("previous") or "", e.get("forecast") or "", e.get("actual") or ""])
            continue
        if cty not in COUNTRY_KO or imp not in ("High", "Medium") or (cty != "USD" and imp != "High"):
            continue
        if cty == "USD" and imp != "High" and "Speaks" in title:
            continue
        ko = OTHER_KO.get(title)
        ev.append({"date": t.date().isoformat(), "time": t.strftime("%H:%M"), "country": COUNTRY_KO[cty],
                   "title": f"{ko} ({title})" if ko else title, "imp": 3 if imp == "High" else 2, "kind": "macro",
                   "rows": [[ko or title, e.get("previous") or "", e.get("forecast") or "", e.get("actual") or ""]]
                   if (e.get("forecast") or e.get("previous")) else []})
    # FRED 발표 일정으로 2주 이후(ForexFactory 범위 밖) 미국 지표 보충
    for d, name in fred_release_dates():
        for pat, g, et in FRED_GROUP:
            if pat.lower() in name.lower():
                t = et_to_kst(d, et)
                if s_iso <= t.date().isoformat() <= e_iso:
                    groups.setdefault((t.date().isoformat(), g), {"t": t, "rows": [], "imp": None})
    for d in C.FOMC_DATES:
        t = et_to_kst(d, "14:00")
        if s_iso <= t.date().isoformat() <= e_iso:
            groups.setdefault((t.date().isoformat(), "FOMC"), {"t": t, "rows": [], "imp": "High"})
    for (day, g), gi in groups.items():
        name, imp, mkey = GROUP_INFO.get(g, (g, 2, None))
        ev.append({"date": day, "time": gi["t"].strftime("%H:%M"), "country": "미국", "title": name, "imp": imp,
                   "kind": "macro", "mkey": mkey, "rows": gi["rows"]})
    ev += kr_export_dates(start, end)
    if KR_EVENTS.exists():
        for e in json.loads(KR_EVENTS.read_text("utf-8")):
            if s_iso <= e["date"] <= e_iso:
                ev.append({"country": "한국", "time": "", "kind": "macro",
                           "imp": 3 if e.get("impact", "High") == "High" else 2,
                           "mkey": "BOK" if "금통위" in e.get("title", "") else None,
                           **{k: v for k, v in e.items() if k != "impact"}})
    # 실적: 미국(Nasdaq) · 한국(KIND)
    us = nasdaq_earnings(TODAY, max(1, (end - TODAY).days + 1))
    px_syms = [x["symbol"] for x in sorted(us, key=lambda x: -x["mcap"])[:40]]
    for x in us:
        if x["when"] == "장후":
            t = et_to_kst(x["date"], "16:05")
        elif x["when"] == "장전":
            t = et_to_kst(x["date"], "07:00")
        else:
            t = et_to_kst(x["date"], "12:00")
        eps, ly = fnum(x["eps"]), fnum(x["lastEps"])
        growth = f"{(eps / ly - 1) * 100:+.0f}%" if eps is not None and ly and ly > 0 else "-"
        nm = re.sub(r",? (Inc|Corp|Corporation|Incorporated|Holdings|Ltd|plc|Co)\.?$", "", x["name"] or x["symbol"]).strip()
        ev.append({"date": t.date().isoformat(), "time": t.strftime("%H:%M") if x["when"] else "", "country": "미국",
                   "title": f'{nm} ({x["symbol"]})',
                   "symbol": x["symbol"], "kind": "earn_us", "imp": 3 if x["mcap"] >= 500 else 2 if x["mcap"] >= 100 else 1,
                   "fc": x["eps"] or "", "pv": x["lastEps"] or "", "tag": x["when"] or "시간 미정",
                   "rows": [["회계분기", x["fq"] or "-", ""], ["EPS 컨센서스", x["eps"] or "-", f"애널리스트 {x['nEst']}명" if x["nEst"] else ""],
                            ["전년 동기 EPS", x["lastEps"] or "-", f"예상 증가율 {growth}"],
                            ["시가총액", f"${x['mcap']:,}B", x["when"] or "시간 미정"]]})
    kr = kind_earnings(TODAY, end)
    for x in kr:
        ev.append({"date": x["date"], "time": x["time"], "country": "한국", "title": f"{x['corp']} {x['title']}",
                   "code": x["code"], "kind": "earn_kr", "imp": 2 if x["mk"] == "1" else 1,
                   "rows": [["발표", x["title"], x["time"] or "시간 미정"], ["시장", "코스피" if x["mk"] == "1" else "코스닥", x["code"]]]})
    # 실적 종목 주가(1년)
    px = {}
    got = yahoo_long(px_syms, "2y", quiet=True)
    for sym, s in got.items():
        px[sym] = _px_stats(s)
    kr_codes = [x["code"] for x in kr][:40]
    if kr_codes:
        mk = {x["code"]: x["mk"] for x in kr}
        got = yahoo_long([c + (".KS" if mk[c] == "1" else ".KQ") for c in kr_codes], "2y", quiet=True)
        for t, s in got.items():
            px[t.split(".")[0]] = _px_stats(s)
    ev = [e for e in ev if s_iso <= e["date"] <= e_iso]
    ev.sort(key=lambda e: (e["date"], e.get("time") or "99:99", -e.get("imp", 1)))
    return {"start": s_iso, "end": e_iso, "events": ev, "px": px,
            "earnings": [x for x in us if x["date"] <= e_iso]}


# ── 경제지표 ────────────────────────────────────────────────
# (판단 문구, 성격, 시장 영향) — 성격: hawk 금리 상승 요인 / dove 금리 하락 요인 / flat 중립
MACRO_TXT = {
    "infl": {1: ("물가 재가속", "hawk", "연준 금리인하 기대 약화 → 美 국채금리·달러 상승 압력. 장기채와 고PER 성장주에 부담, 원화 약세 요인."),
             -1: ("물가 둔화", "dove", "금리인하 기대 강화 → 금리 하락·채권 강세에 우호. 성장주 밸류에이션 부담 완화."),
             0: ("물가 횡보", "flat", "추세 변화가 크지 않음 → 다음 발표가 예상치를 웃도는지·밑도는지에 시장 반응이 갈림.")},
    "kr_infl": {1: ("물가 재가속", "hawk", "한국은행 인하 여력 축소 → 국고채 금리 상승 압력, 원화 채권 약세 요인."),
                -1: ("물가 둔화", "dove", "한국은행 인하 여력 확대 → 국고채 금리 하락, 채권에 우호."),
                0: ("물가 횡보", "flat", "한국은행 정책 경로에 주는 영향 제한적.")},
    "br_infl": {1: ("물가 재가속", "hawk", "Selic 인하 지연 가능성 → 브라질 국채 금리 상승(가격 하락), 헤알 변동성 확대."),
                -1: ("물가 둔화", "dove", "Selic 인하 기대 강화 → 브라질 국채 가격 상승에 우호."),
                0: ("물가 횡보", "flat", "브라질 통화정책 경로 변화 제한적.")},
    "lab_pos": {1: ("고용 개선", "hawk", "경기 견조 신호 → 금리인하 기대 후퇴, 금리 상승. 경기민감주에 우호, 채권엔 부담."),
                -1: ("고용 둔화", "dove", "금리인하 기대 강화 → 美 금리 하락·채권 강세. 둔화가 깊어지면 경기민감주에 부담."),
                0: ("고용 유지", "flat", "고용 흐름 변화 제한적.")},
    "lab_neg": {1: ("고용 둔화", "dove", "금리인하 기대 강화 → 美 금리 하락·채권 강세. 둔화가 깊어지면 경기민감주에 부담."),
                -1: ("고용 개선", "hawk", "경기 견조 신호 → 금리인하 기대 후퇴, 금리 상승. 경기민감주에 우호, 채권엔 부담."),
                0: ("고용 유지", "flat", "고용 흐름 변화 제한적.")},
    "growth": {1: ("경기 개선", "hawk", "성장 기대 상승 → 경기민감주·소형주에 우호, 금리 상승 압력."),
               -1: ("경기 둔화", "dove", "성장 우려 → 금리 하락·채권에 우호, 방어주 상대 강세."),
               0: ("경기 횡보", "flat", "경기 방향 신호가 뚜렷하지 않음.")},
    "bei": {1: ("기대인플레 상승", "hawk", "장기금리 상승 압력. 금·원자재 등 실물자산이 상대적으로 유리."),
            -1: ("기대인플레 하락", "dove", "장기금리 하락 요인, 채권에 우호."),
            0: ("기대인플레 안정", "flat", "장기 물가 기대 변화 제한적.")},
}
MACRO_SCEN = {  # 예상 상회 / 하회 시 통상 반응
    "infl": ("금리·달러↑, 성장주 부담", "금리↓, 채권·성장주 우호"),
    "kr_infl": ("국고채 금리↑", "국고채 금리↓"),
    "lab_pos": ("인하 기대↓ 금리↑", "인하 기대↑ 금리↓"),
    "lab_neg": ("인하 기대↑ 금리↓", "고용 견조 확인, 금리↑"),
    "growth": ("경기민감주↑ 금리↑", "방어주·채권 선호"),
}


def _curve_txt(v, d):
    if v < 0:
        return ("장단기 역전", "dove", "10년물 금리가 2년물보다 낮은 상태 → 시장이 향후 금리인하·경기 둔화를 반영. 과거 경기 침체에 앞서 나타난 경우가 많은 신호.")
    if d > 0:
        return ("스티프닝(차이 확대)", "hawk" if v > 0.5 else "flat",
                "장기물 금리가 상대적으로 더 높아지는 구간 → 은행 순이자마진에 우호, 장기채 가격엔 부담. 역전이 풀리는 국면은 과거 경기 둔화와 맞물린 경우가 있었음.")
    if d < 0:
        return ("플래트닝(차이 축소)", "dove", "장기물 금리가 상대적으로 덜 오르거나 더 내림 → 성장 기대 약화 신호, 장기채에 상대적으로 우호.")
    return ("커브 안정", "flat", "장단기 금리차 변화 제한적.")


def _monthly(s: pd.Series, freq: str) -> pd.Series:
    s = s.dropna()
    s.index = pd.to_datetime(s.index)
    if freq == "Q":
        return s.resample("QS").last()
    return s.resample("MS").last()  # 결측월(예: 2025년 10월 셧다운)도 빈칸으로 남겨 달력 기준으로 비교


def _ratio_change(s: pd.Series, per: int) -> tuple[pd.Series, pd.Series]:
    """달력 기준 변화율(%). 비교 기준월이 비어 있으면 앞뒤 달 로그 보간값을 쓰고 표시(est=True)."""
    filled = pd.Series(np.exp(np.log(s.where(s > 0)).interpolate(limit_area="inside")), index=s.index)
    base_raw, base = s.shift(per), filled.shift(per)
    out = (s / base - 1) * 100
    est = base_raw.isna() & base.notna()
    return out.dropna(), est.reindex(out.dropna().index).fillna(False)


def _label(d: pd.Timestamp, freq: str) -> str:
    if freq == "Q":
        return f"{d.year} Q{(d.month - 1) // 3 + 1}"
    if freq == "M":
        return d.strftime("%Y.%m")
    return d.strftime("%y.%m.%d")


def _fmtv(v, dec, unit=""):
    return "-" if v is None or pd.isna(v) else f"{v:,.{dec}f}{unit}"


def _macro_next(key: str, idx_raw: pd.Series | None, typ: str, dec: int, unit: str) -> dict | None:
    """다음 발표일(FRED 일정) + 시장 예상치(ForexFactory) + 예상 상회·하회 시 시나리오."""
    spec = C.MACRO_NEXT.get(key)
    if not spec:
        return None
    rel_name, et, ff_titles = spec
    cands = []
    for d, name in fred_release_dates():
        if rel_name.lower() in name.lower():
            t = et_to_kst(d, et)
            if t > NOW:
                cands.append(t)
    ff = [e for e in ff_raw() if e.get("country") == "USD" and not e.get("actual")]
    ff_hit = None
    for title, mode in ff_titles:
        for e in ff:
            if e.get("title") == title and e.get("forecast"):
                t = datetime.fromisoformat(e["date"]).astimezone(KST)
                if t <= NOW:
                    continue
                if cands and abs((t.date() - min(cands).date()).days) > 1:
                    continue
                ff_hit = (e, mode, t)
                break
        if ff_hit:
            break
    when = min(cands) if cands else (ff_hit[2] if ff_hit else None)
    if when is None:
        return None
    out = {"date": when.strftime("%Y-%m-%d"), "time": when.strftime("%H:%M"), "fc": "", "fc_note": ""}
    if ff_hit:
        e, mode, _ = ff_hit
        if mode == "mm" and idx_raw is not None:
            mm = fnum(e["forecast"])
            imp = _implied_yoy(idx_raw, mm)
            if imp is not None:
                out["fc"] = f"≈{imp:.{max(dec, 1)}f}%"
                out["fc_note"] = f"전월비 예상 {e['forecast']}로 추정한 전년비"
                out["fc_num"] = r2(imp, 2)
        else:
            n = fnum(e["forecast"])
            out["fc"] = e["forecast"]
            out["fc_num"] = n
            out["fc_note"] = f"ForexFactory 예상치 ({e['title']})"
        if e.get("previous"):
            out["ff_prev"] = e["previous"]
    up, dn = MACRO_SCEN.get(typ, ("", ""))
    out["up"], out["dn"] = up, dn
    return out


def _implied_yoy(idx: pd.Series, mm) -> float | None:
    """(최근 지수 × (1+전월비 예상)) ÷ 12개월 전 같은 달 지수 − 1. 기준월이 비면 앞뒤 달 로그 보간."""
    if mm is None:
        return None
    m = _monthly(idx, "M")
    m = m[m.index <= m.last_valid_index()] if m.last_valid_index() is not None else m
    if len(m) < 14 or pd.isna(m.iloc[-1]):
        return None
    filled = np.exp(np.log(m).interpolate(limit_area="inside"))
    tgt = m.index[-1] + pd.DateOffset(months=1)
    base_d = tgt - pd.DateOffset(years=1)
    if base_d not in filled.index or pd.isna(filled.loc[base_d]):
        return None
    return float((m.iloc[-1] * (1 + mm / 100) / filled.loc[base_d] - 1) * 100)


def _macro_item(spec: tuple, raw: pd.Series, src: str) -> dict:
    key, name, sid, kind, typ, thr, target, unit, dec, freq = spec
    est = None
    if freq in ("M", "Q"):
        s = _monthly(raw, freq)
        per = 4 if freq == "Q" else 12
        if kind == "yoy":
            v, est = _ratio_change(s, per)
        elif kind == "mom":
            v, est = _ratio_change(s, 1)
        elif kind == "diff":
            v = s.diff().dropna()
        elif kind == "k":
            v = (s / 1000).dropna()
        else:
            v = s.dropna()
    else:
        v = raw.dropna() / (1000 if kind == "k" else 1)
    v = v.dropna()
    if len(v) < 6:
        raise RuntimeError("자료 부족")
    last_d, cur = v.index[-1], float(v.iloc[-1])
    u = unit if unit in ("%", "%p") else ""
    if freq == "W":
        a4, b4 = float(v.iloc[-4:].mean()), float(v.iloc[-8:-4].mean())
        ch = a4 - b4
        prev = float(v.iloc[-2])
        ref = f"4주 평균 {_fmtv(a4, dec)} (직전 4주 {_fmtv(b4, dec)}) · 이전 주 {_fmtv(prev, dec)}"
    elif freq == "D":
        base = _asof(v, last_d - pd.Timedelta(days=30))
        ch = cur - float(base) if base is not None else 0.0
        prev = float(v.iloc[-2])
        ref = f"1개월 전 {_fmtv(base, dec, u)} 대비 {ch:+.2f}%p"
    else:
        prev = float(v.iloc[-2])
        avg3 = float(v.iloc[-4:-1].mean())
        ch = cur - avg3
        ref = f"이전 {_fmtv(prev, dec, u)} · 직전 3회 평균 {_fmtv(avg3, dec, u)}"
    if target is not None:
        ref += f" · 목표({target:g}%) 대비 {cur - target:+.1f}%p"
    if est is not None and len(est) and bool(est.iloc[-1]):
        ref += " · 1년 전 값이 비어 있어 앞뒤 달로 보간"
    d = 1 if ch > thr else -1 if ch < -thr else 0
    if typ == "curve":
        tag, tone, impact = _curve_txt(cur, d)
    else:
        tag, tone, impact = MACRO_TXT[typ][d]
    if freq == "D":
        wk = v.groupby(v.index.to_period("W-FRI")).last()
        wk.index = wk.index.to_timestamp(how="end").normalize()
        rec = wk.iloc[-6:]
    else:
        rec = v.iloc[-6:]
    recent = [[_label(i, "D" if freq in ("W", "D") else freq), r2(x, dec)] for i, x in rec.items()]
    if freq == "D":
        series = compress(v[v.index >= last_d - pd.DateOffset(years=10)], 3, 730, 2)
    else:
        series = [[i.strftime("%Y-%m-%d"), r2(x, max(dec, 2))] for i, x in v[v.index >= last_d - pd.DateOffset(years=10)].items()]
    return {"key": key, "name": name, "unit": unit, "dec": dec, "freq": freq, "typ": typ, "source": src,
            "date": _label(last_d, freq), "value": r2(cur, max(dec, 2)), "prev": r2(prev, max(dec, 2)),
            "tag": tag, "tone": tone, "dir": {"hawk": "금리↑", "dove": "금리↓"}.get(tone, "중립"),
            "ref": ref, "impact": impact, "recent": recent, "bar": kind in ("diff", "mom") or freq == "Q",
            "comment": f"{tag} · {ref}", "series": series}


def build_macro() -> list:
    rows = []
    start = f"{TODAY.year - 11}-01-01"   # 10년 차트 + 전년비 계산용 1년
    for spec in C.US_MACRO:
        key, name, sid = spec[0], spec[1], spec[2]
        try:
            raw = fred(sid, start)
            it = _macro_item(spec, raw, "FRED")
            it["next"] = _macro_next(key, raw if spec[3] in ("yoy", "mom") else None, spec[4], spec[8], spec[7])
            rows.append(it)
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"{name}: {e}")
    try:
        s = ecos("901Y009", "M", "0", f"{TODAY.year - 11}01", TODAY.strftime("%Y%m"))
        it = _macro_item(("KR_CPI", "韓 소비자물가 (전년비)", "", "yoy", "kr_infl", 0.1, 2.0, "%", 1, "M"), s, "한국은행 ECOS")
        it["next"] = None
        rows.append(it)
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"한국 CPI: {e}")
    try:
        js = get("https://api.bcb.gov.br/dados/serie/bcdata.sgs.13522/dados",   # 'ultimos'는 최대 20건이라 기간으로 조회
                 params={"formato": "json", "dataInicial": (TODAY - timedelta(days=3600)).strftime("%d/%m/%Y"),
                         "dataFinal": TODAY.strftime("%d/%m/%Y")}).json()
        s = pd.Series({datetime.strptime(d["data"], "%d/%m/%Y"): float(d["valor"]) for d in js}).sort_index()
        it = _macro_item(("BR_IPCA", "브라질 IPCA (12개월 누적)", "", "level", "br_infl", 0.1, 3.0, "%", 1, "M"), s, "브라질 중앙은행")
        it["next"] = None
        rows.append(it)
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"브라질 IPCA: {e}")
    return rows


def macro_summary(rows: list) -> dict:
    cnt = {k: sum(1 for r in rows if r.get("tone") == k) for k in ("hawk", "dove", "flat")}
    lean = "hawk" if cnt["hawk"] > cnt["dove"] + 1 else "dove" if cnt["dove"] > cnt["hawk"] + 1 else "flat"
    msg = {"hawk": "최근 지표는 전반적으로 <b>물가·경기 견조</b> 쪽 → 금리인하 기대가 약해지기 쉬운 환경(금리·달러 상승, 성장주 변동성 유의).",
           "dove": "최근 지표는 전반적으로 <b>물가·경기 둔화</b> 쪽 → 금리인하 기대가 커지기 쉬운 환경(채권 우호, 경기민감주는 선별 접근).",
           "flat": "지표 신호가 <b>엇갈리는</b> 상태 → 물가·고용 같은 핵심 발표가 예상치를 웃도는지·밑도는지에 따라 시장 반응이 갈릴 수 있음."}[lean]
    upcoming = sorted([{"key": r["key"], "name": r["name"], **r["next"]} for r in rows if r.get("next")],
                      key=lambda x: (x["date"], x["time"]))
    return {**cnt, "lean": lean, "msg": msg, "upcoming": upcoming[:8]}


# ── 수출 ─────────────────────────────────────────────────────
def customs_item(hs: str, start_ym: str, end_ym: str) -> dict[str, float]:
    key = os.environ.get("DATA_GO_KR_KEY")
    if not key:
        raise RuntimeError("DATA_GO_KR_KEY 미설정")
    url = "https://apis.data.go.kr/1220000/nitemtrade/getNitemtradeList"
    import time
    last_err = None
    for wait in (0, 5):   # (12/21) GitHub 서버에서 접속이 자주 끊겨 한 번 더 시도
        if wait:
            time.sleep(wait)
        try:
            r = requests.get(url, params={"serviceKey": key, "strtYymm": start_ym, "endYymm": end_ym, "hsSgn": hs},
                             headers=UA, timeout=30)
            r.raise_for_status()
            root = ET.fromstring(r.content)
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
    else:
        raise last_err
    out: dict[str, float] = {}
    for it in root.iter("item"):
        ym = (it.findtext("year") or "").replace(".", "")
        if not re.fullmatch(r"\d{6}", ym):
            continue  # '총계' 행 제외
        val = float(it.findtext("expDlr") or 0)
        out[ym] = out.get(ym, 0) + val
    return out


EXPORT_STORE = OUT.parent / "exports_store.json"
EXPORT_REFRESH_DAYS = 7      # 월간 자료라 품목마다 이 기간 안에 받은 최신 달 자료가 있으면 다시 받지 않음


def _export_store() -> dict:
    try:
        return json.loads(EXPORT_STORE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def build_exports() -> dict:
    """(12/21) 품목별 마지막 성공값을 exports_store.json 에 보관.
    관세청 API 가 실패한 품목은 화면에서 빠지지 않고 저장값을 '이전 수집값'으로 표시
    (12/13 이후 반도체가 통째로 빠졌던 문제)."""
    end = TODAY.replace(day=1) - timedelta(days=1)
    start = date(end.year - 2, 1, 1)
    s_ym, e_ym = start.strftime("%Y%m"), end.strftime("%Y%m")
    store = _export_store()
    items = []
    total: dict[str, float] = {}
    fails = 0   # 연속 실패 품목 수: 2개 연속 실패면 이번 실행은 API 를 더 부르지 않음 (실행 시간 보호)
    for name, codes in C.EXPORT_ITEMS:
        saved = store.get(name) or {}
        if fails >= 2:
            if saved.get("item"):
                items.append({**saved["item"], "cached": True})
            continue
        try:
            fresh_days = (TODAY - date.fromisoformat(saved.get("fetched", "1900-01-01"))).days
        except ValueError:
            fresh_days = 9999
        if saved.get("item") and saved["item"].get("month", "").replace("-", "") >= e_ym and fresh_days < EXPORT_REFRESH_DAYS:
            items.append({**saved["item"]})   # 이번 달 자료를 최근에 받아 둠 → API 호출 생략
            continue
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
            fails += 1
            if saved.get("item"):
                items.append({**saved["item"], "cached": True})
            if "미설정" in str(e):
                break
            continue
        if not agg:
            if saved.get("item"):
                items.append({**saved["item"], "cached": True})
            continue
        months = sorted(agg)
        last = months[-1]
        prev_y = f"{int(last[:4]) - 1}{last[4:]}"
        cur = agg[last] / 1e6
        yoy = r2((agg[last] / agg[prev_y] - 1) * 100) if agg.get(prev_y) else None
        for k, v in agg.items():
            total[k] = total.get(k, 0) + v
        fails = 0
        item = {"name": name, "hs": ", ".join(codes), "month": f"{last[:4]}-{last[4:]}",
                "value": r2(cur, 0), "yoy": yoy,
                "series": [[f"{m[:4]}-{m[4:]}", r2(agg[m] / 1e6, 0)] for m in months[-25:]]}
        items.append(item)
        store[name] = {"fetched": TODAY.isoformat(), "item": item}
    try:
        EXPORT_STORE.parent.mkdir(parents=True, exist_ok=True)
        EXPORT_STORE.write_text(json.dumps(clean(store), ensure_ascii=False, allow_nan=False), "utf-8")
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"수출 저장본: {e}")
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
def add_research(data, prev):
    sources = dict(BR_FIXED)
    try:
        js = get("https://api.bcb.gov.br/dados/serie/bcdata.sgs.432/dados",
                 params={"formato": "json", "dataInicial": (TODAY-timedelta(days=420)).strftime("%d/%m/%Y"),
                         "dataFinal": TODAY.strftime("%d/%m/%Y")}).json()
        sources["selic"] = pd.Series({datetime.strptime(d["data"], "%d/%m/%Y"):float(d["valor"]) for d in js})
    except Exception as exc:
        ERRORS.append("Selic: " + type(exc).__name__)
    tickers = ["SPY","IWF","IWD","IWM","RSP","SPHB","SPLV","QUAL","BRL=X"]
    try:
        sources.update(yahoo_long(tickers, "2y"))
    except Exception as exc:
        ERRORS.append("ETF: " + type(exc).__name__)
    result = {}
    for k in ["yield","price","selic"] + tickers:
        try:
            series = sources[k].dropna().sort_index()
            series = series[~series.index.duplicated(keep="last")]
            series = series[series.index <= pd.Timestamp(TODAY)]
            if len(series) < 2:
                raise ValueError()
            result[k] = {"s":series_points(series), "fallback":False}
        except Exception:
            prior = prev.get("research", {}).get(k)
            if prior:
                result[k] = {**prior, "fallback":True}
            ERRORS.append("research: " + k)
    data["research"] = result
    exports = data.get("exports") or {}
    current = exports.get("items", [])
    names = {x["name"] for x in current}
    for old in (prev.get("exports") or {}).get("items", []):
        if old["name"] not in names:
            current.append({**old, "cached":True})
    if current:
        exports["items"] = sorted(current, key=lambda x:-x["value"])
        data["exports"] = exports


# ── (12/21) 날짜 역행·항목 누락 방지 ─────────────────────────
STALE_KEEP_DAYS = 7   # 직전 값을 대신 보여줄 최대 기간(자료 기준일 기준)


def keep_newer(key: str, new, old):
    """야후 등이 마지막 봉을 빠뜨려 새 값의 날짜가 직전 실행보다 오래된 경우,
    또는 항목이 통째로 빠진 경우 직전 값을 유지하고 fallback 표시.
    (예: 12/16 저녁 S&P500·나스닥·다우가 12/14 값으로 되돌아감)"""
    if not isinstance(new, list) or not isinstance(old, list) or not old:
        return new, []
    grouped = any(isinstance(x, dict) and "items" in x for x in old + new)
    kept: list[str] = []

    def fresh_enough(d: str) -> bool:
        try:
            return (TODAY - date.fromisoformat(str(d)[:10])).days <= STALE_KEEP_DAYS
        except ValueError:
            return False

    def merge(new_items: list, old_items: list) -> list:
        out = list(new_items)
        idx = {x.get("name"): i for i, x in enumerate(out) if isinstance(x, dict)}
        for o in old_items:
            if not isinstance(o, dict) or not o.get("date"):
                continue
            nm = o.get("name")
            if nm in idx:
                n = out[idx[nm]]
                if str(n.get("date") or "") < str(o["date"]) and fresh_enough(o["date"]):
                    out[idx[nm]] = {**o, "fallback": True}
                    kept.append(nm)
            elif fresh_enough(o["date"]):
                out.append({**o, "fallback": True})
                kept.append(nm)
        return out

    if grouped:
        res = [dict(g) for g in new]
        gidx = {g.get("group"): i for i, g in enumerate(res)}
        for og in old:
            if not isinstance(og, dict) or "items" not in og:
                continue
            if og.get("group") in gidx:
                g = res[gidx[og["group"]]]
                g["items"] = merge(g.get("items") or [], og["items"])
            else:
                items = merge([], og["items"])
                if items:
                    res.append({**og, "items": items})
        out = res
    else:
        out = merge(new, old)
    if kept:
        log(f"  {key}: 새 값이 더 오래되었거나 빠져서 직전 값 유지 {kept}")
    return out, kept


def archive(data):
    # Keep small, timestamped snapshots without news, logs or full chart histories.
    folder = OUT.parent / "history"
    folder.mkdir(exist_ok=True)
    stamp = NOW.strftime("%Y%m%d-%H%M%S")
    snap = {k:data.get(k) for k in ("updated","stale")}
    for k in ("conditions","research"):
        snap[k] = {name:{"last":(v.get("s") or v.get("series"))[-1], "fallback":v.get("fallback",False)}
                   for name,v in data.get(k,{}).items()}
    for k in ("rates","assets","macro","fx","exports"):
        items = data.get(k) or []
        if k in ("rates","assets"):
            items = [x for group in items for x in group["items"]]
        if k == "exports":
            items = items.get("items",[]) if isinstance(items,dict) else []
        snap[k] = [{key:x[key] for key in ("name","date","month","value","cached") if key in x} for x in items]
    path = folder / (stamp+".json")
    path.write_text(json.dumps(clean(snap), ensure_ascii=False, allow_nan=False, default=str), "utf-8")
    data["history"] = [p.stem for p in sorted(folder.glob("*.json"), reverse=True)[:60]]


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
            elif key in ("rates", "fx", "assets", "sentiment") and not prev.get("sample"):
                val, _ = keep_newer(key, val, prev.get(key) or [])
            data[key] = val
        except Exception as e:  # noqa: BLE001
            ERRORS.append(f"[{key}] {e}")
            traceback.print_exc()
            if key in prev:
                data[key] = prev[key]
                stale.append(key)
    try:
        data["macro_summary"] = macro_summary(data.get("macro") or [])
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"[macro_summary] {e}")
    data["krLiquidity"] = korea_liquidity({} if prev.get("sample") else prev.get("krLiquidity", {}))
    data["conditions"] = build_conditions(prev.get("conditions") or {})
    if prev.get("sample"): prev = {}
    add_research(data, prev)
    data["stale"] = stale
    archive(data)
    data["errors"] = [e.split(":")[0][:60] + ": 수집 확인 필요" for e in ERRORS[:80]]
    data["item_status"] = item_status(data, prev)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(clean(data), ensure_ascii=False, separators=(",", ":"), default=str), "utf-8")
    log(f"완료: {OUT} ({OUT.stat().st_size/1024:.0f} KB), 오류 {len(ERRORS)}건, 이전값 유지 {stale}")
    for e in ERRORS:
        log("  ! " + e)


def item_status(data: dict, prev: dict) -> list:
    """항목별 최신 여부 (2026-12-21 추가). 묶음 단위 stale 만으로는 묶음 안 한 항목이 실패해 지난 값이 나가도 알 수 없어서,
    실패한 항목마다 '언제부터 실패 중인지'를 이어서 기록한다. 이 파일을 읽는 도구는 여기에 있는 항목을 계산에서 빼거나 '지난 값'으로 표시한다.
    status: 실패(이전 값 유지) / 대체 값(fallback) / 묶음 전체 이전 값"""
    today = NOW.strftime("%Y-%m-%d")
    before = {x["item"]: x for x in (prev.get("item_status") or []) if isinstance(x, dict) and x.get("item")}
    rows = {}
    for e in ERRORS:
        name = (e[1:e.index("]")] if e.startswith("[") and "]" in e else e.split(":")[0]).strip()[:60]
        if name:
            rows[name] = "실패(이전 값 유지)"
    for k, v in (data.get("krLiquidity") or {}).items():
        if isinstance(v, dict) and v.get("fallback"):
            rows[f"krLiquidity.{k}"] = "대체 값(fallback)"
    for name in FALLBACKS:
        rows[name] = "대체 값(fallback)"
    for k in data.get("stale") or []:
        rows[k] = "묶음 전체 이전 값"
    out = []
    for name, st in rows.items():
        since = (before.get(name) or {}).get("since") or today
        try:
            days = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(since, "%Y-%m-%d")).days
        except Exception:  # noqa: BLE001
            days = 0
        out.append({"item": name, "status": st, "since": since, "days": days})
    return sorted(out, key=lambda x: -x["days"])


if __name__ == "__main__":
    main()
