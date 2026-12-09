"""화면 확인용 샘플 데이터 생성기 (실제 시세 아님).

외부 소스 대신 임의 시계열을 넣어 fetch_data.py 의 계산 로직을 그대로 통과시킵니다.
첫 Actions 실행 전에 화면이 비어 보이지 않도록 저장소에 들어가는 market.json 도 이걸로 만듭니다.
"""
import json
import random
import sys
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
import fetch_data as F  # noqa: E402

rng = np.random.default_rng(7)
random.seed(7)
idx = pd.bdate_range(end=pd.Timestamp(F.TODAY), periods=520)

LEVEL = {"^KS11": 2650, "^KQ11": 760, "^GSPC": 6100, "^IXIC": 20100, "^DJI": 44000, "^N225": 39500,
         "000001.SS": 3400, "^HSI": 20500, "^STOXX50E": 5100, "CL=F": 68, "BZ=F": 72, "GC=F": 2700,
         "SI=F": 31, "HG=F": 4.3, "NG=F": 3.2, "BTC-USD": 98000, "ETH-USD": 3600, "KRW=X": 1395,
         "JPYKRW=X": 9.15, "EURKRW=X": 1470, "CNYKRW=X": 191, "BRLKRW=X": 232, "DX-Y.NYB": 106, "^VIX": 16}


def walk(level, vol=0.011, drift=0.0003):
    r = rng.normal(drift, vol, len(idx))
    s = np.exp(np.cumsum(r))
    return pd.Series(level * s / s[-1], index=idx)


def fake_yahoo(tickers):
    out = {}
    for t in tickers:
        if t not in F._YF_CACHE:
            lvl = LEVEL.get(t, rng.uniform(20, 300))
            vol = 0.03 if "USD" in t and t.startswith(("BTC", "ETH")) else 0.004 if "=X" in t or "DX" in t else 0.012
            if t == "^VIX":
                F._YF_CACHE[t] = pd.Series(np.clip(16 + np.cumsum(rng.normal(0, .8, len(idx))) * .3, 10, 40), index=idx)
            else:
                F._YF_CACHE[t] = walk(lvl, vol, rng.normal(0.0004, 0.0004))
        out[t] = F._YF_CACHE[t]
    return out


def rate_walk(level, vol=0.03):
    s = pd.Series(np.cumsum(rng.normal(0, vol, len(idx))), index=idx)
    return s - s.iloc[-1] + level


RATE_LV = {"DGS3": 4.05, "DGS10": 4.22, "DGS30": 4.45, "010200000": 2.62, "010210000": 2.85, "010230000": 2.78}


def fake_fred(sid, start="2018-01-01"):
    if sid in RATE_LV:
        return rate_walk(RATE_LV[sid])
    m = pd.date_range(end=pd.Timestamp(F.TODAY).replace(day=1) - pd.DateOffset(months=1), periods=140, freq="MS")
    base = {"CPIAUCSL": 320, "CPILFESL": 325, "PPIFIS": 148, "PCEPILFE": 125, "PAYEMS": 159500,
            "RSAFS": 725000, "CES0500000003": 36.2, "INDPRO": 103, "JTSJOL": 7600}
    if sid in base:
        g = 1 + rng.normal(0.0024, 0.0015, len(m))
        s = pd.Series(np.cumprod(g), index=m)
        s = s / s.iloc[-1] * base[sid]
        if sid in ("CPIAUCSL", "CPILFESL", "CES0500000003"):  # 2025년 10월 셧다운 결측 재현
            s = s.drop(pd.Timestamp("2025-10-01"), errors="ignore")
        return s
    lv = {"UNRATE": 4.2, "UMCSENT": 71, "T10YIE": 2.3, "T10Y2Y": 0.35, "A191RL1Q225SBEA": 2.4,
          "IRLTLT01BRM156N": 13.2}
    if sid == "A191RL1Q225SBEA":
        q = pd.date_range(end=pd.Timestamp(F.TODAY), periods=44, freq="QS")
        return pd.Series(2.2 + rng.normal(0, 1.2, len(q)), index=q)
    if sid == "ICSA":
        w = pd.date_range(end=pd.Timestamp(F.TODAY), periods=560, freq="W-SAT")
        return pd.Series(225000 + rng.normal(0, 9000, len(w)), index=w)
    if sid in ("T10YIE", "T10Y2Y", "VIXCLS"):
        d = pd.bdate_range(end=pd.Timestamp(F.TODAY) - pd.Timedelta(days=1), periods=2800)
        if sid == "VIXCLS":
            return pd.Series(np.clip(17 + np.cumsum(rng.normal(0, .9, len(d))) * .15, 10, 60), index=d)
        x = pd.Series(np.cumsum(rng.normal(0, 0.02, len(d))), index=d)
        return x - x.iloc[-1] + lv[sid]
    return pd.Series(lv.get(sid, 50) + np.cumsum(rng.normal(0, .15, len(m))) * .3, index=m)


_LONG = {}


def fake_yahoo_long(tickers, period="5y", quiet=False):
    n = {"2y": 504, "5y": 1260, "10y": 2520}.get(period, 1260)
    di = pd.bdate_range(end=pd.Timestamp(F.TODAY), periods=n)
    out = {}
    for t in tickers:
        k = (t, period)
        if k not in _LONG:
            if t.endswith(".KQ") and rng.random() < .5:
                continue
            lvl = LEVEL.get(t, rng.uniform(20, 300) if not t[0].isdigit() else rng.uniform(5000, 90000))
            if t == "^VIX":
                _LONG[k] = pd.Series(np.clip(17 + np.cumsum(rng.normal(0, .9, n)) * .15, 10, 60), index=di)
            else:
                r = rng.normal(rng.normal(0.0004, 0.0004), 0.013, n)
                x = np.exp(np.cumsum(r))
                _LONG[k] = pd.Series(lvl * x / x[-1], index=di)
        out[t] = _LONG[k]
    return out


def fake_ff():
    mon = T0 - timedelta(days=T0.weekday())
    def iso(dd, hh, mm):
        return F.et_to_kst((mon + timedelta(days=dd)).isoformat(), f"{hh:02d}:{mm:02d}").isoformat()
    ev = [(2, 8, 30, "CPI m/m", "0.3%", "0.2%"), (2, 8, 30, "CPI y/y", "", "3.4%"), (2, 8, 30, "Core CPI m/m", "0.3%", "0.2%"),
          (2, 14, 0, "Federal Funds Rate", "4.25%", "4.00%"), (2, 14, 0, "FOMC Statement", "", ""),
          (3, 8, 30, "Unemployment Claims", "205K", "191K"), (3, 8, 30, "PPI m/m", "0.2%", "0.4%"),
          (7, 8, 30, "Retail Sales m/m", "0.4%", "0.2%"), (8, 9, 15, "Industrial Production m/m", "0.1%", "-0.4%"),
          (10, 8, 30, "Unemployment Claims", "210K", "205K"), (11, 8, 30, "Core PCE Price Index m/m", "0.2%", "0.3%"),
          (4, 10, 0, "Prelim UoM Consumer Sentiment", "49.0", "48.0")]
    out = [{"date": iso(d, h, m), "country": "USD", "title": t, "impact": "High", "forecast": f, "previous": p, "actual": ""}
           for d, h, m, t, f, p in ev]
    out.append({"date": iso(4, 22, 0), "country": "JPY", "title": "BOJ Policy Rate", "impact": "High", "forecast": "0.75%", "previous": "0.50%"})
    return out


def fake_rel():
    mon = T0 - timedelta(days=T0.weekday())
    rel = []
    for wk in range(0, 7):
        rel.append(((mon + timedelta(days=3 + 7 * wk)).isoformat(), "Unemployment Insurance Weekly Claims Report"))
    for d, n in ((2, "Consumer Price Index"), (3, "Producer Price Index"), (7, "Advance Monthly Sales for Retail and Food Services"),
                 (8, "G.17 Industrial Production and Capacity Utilization"), (11, "Personal Income and Outlays"),
                 (18, "Gross Domestic Product"), (25, "Employment Situation"), (22, "Job Openings and Labor Turnover Survey"),
                 (4, "Surveys of Consumers"), (32, "Consumer Price Index")):
        rel.append(((mon + timedelta(days=d)).isoformat(), n))
    return rel


def fake_get(url, **kw):
    class R:
        def __init__(self, j): self._j = j
        def json(self): return self._j
    if "cnn.io" in url:
        di = pd.date_range("2020-07-14", pd.Timestamp(T0), freq="B")
        v = np.clip(50 + np.cumsum(rng.normal(0, 3, len(di))) * .25, 3, 97)
        return R({"fear_and_greed": {"score": float(v[-1]), "rating": "fear", "timestamp": f"{T0}T12:00:00",
                                     "previous_close": float(v[-2]), "previous_1_week": float(v[-6]),
                                     "previous_1_month": float(v[-22]), "previous_1_year": float(v[-252])},
                  "fear_and_greed_historical": {"data": [{"x": int(pd.Timestamp(d).timestamp() * 1000), "y": float(x)} for d, x in zip(di, v)]}})
    if "alternative.me" in url:
        di = pd.date_range("2018-02-01", pd.Timestamp(T0))
        v = np.clip(45 + np.cumsum(rng.normal(0, 4, len(di))) * .2, 2, 98)
        return R({"data": [{"value": str(int(x)), "timestamp": str(int(pd.Timestamp(d).timestamp()))} for d, x in zip(di[::-1], v[::-1])]})
    if "bcb.gov.br" in url:
        m = pd.date_range(end=pd.Timestamp(T0).replace(day=1) - pd.DateOffset(months=1), periods=130, freq="MS")
        v = 4.5 + np.cumsum(rng.normal(0, .25, len(m))) * .4
        return R([{"data": d.strftime("%d/%m/%Y"), "valor": f"{x:.2f}"} for d, x in zip(m, v)])
    if "stockhub" in url:
        raise RuntimeError("샘플: StockHub 미사용(자체 산출로 대체 확인)")
    if "m.stock.naver.com" in url and url.endswith("/basic"):
        return R({"stockName": "KODEX " + url.split("/")[-2]})
    raise RuntimeError("샘플 모드: 외부 접속 안 함 " + url[:40])


def fake_nasdaq(start, days):
    rows = [("AVGO", "Broadcom Inc.", 1600, "$1.86", "$1.42", "after"), ("ORCL", "Oracle Corporation", 620, "$1.64", "$1.47", "after"),
            ("ADBE", "Adobe Inc.", 160, "$5.40", "$4.81", "after"), ("COST", "Costco Wholesale Corporation", 420, "$4.27", "$3.82", "after"),
            ("MU", "Micron Technology, Inc.", 230, "$3.95", "$1.79", "after"), ("ACN", "Accenture plc", 210, "$3.73", "$3.59", "pre"),
            ("FDX", "FedEx Corporation", 68, "$4.02", "$3.95", "after"), ("NKE", "Nike, Inc.", 95, "$0.38", "$0.78", "after")]
    return [{"date": (T0 + timedelta(days=1 + i * 2)).isoformat(), "symbol": s, "name": n, "mcap": c, "eps": e, "lastEps": l,
             "nEst": 20 + i, "fq": "Nov/2026", "when": "장후" if w == "after" else "장전"} for i, (s, n, c, e, l, w) in enumerate(rows)]


def fake_kind(start, end):
    return [{"date": (T0 + timedelta(days=1)).isoformat(), "code": "339770", "corp": "교촌에프앤비", "title": "2026년 3분기 실적발표", "mk": "1", "time": "15:00"},
            {"date": (T0 + timedelta(days=6)).isoformat(), "code": "263750", "corp": "펄어비스", "title": "3분기 실적 발표", "mk": "2", "time": ""}]


def fake_ecos(stat, cycle, item, start, end):
    if stat == "901Y009":
        m = pd.date_range(end=pd.Timestamp(F.TODAY), periods=96, freq="MS")
        s = pd.Series(np.cumprod(1 + rng.normal(0.0018, 0.002, len(m))), index=m)
        return s / s.iloc[-1] * 116
    return rate_walk(RATE_LV[item])


def fake_jgb():
    return pd.DataFrame({"3Y": rate_walk(0.92, .015), "10Y": rate_walk(1.62, .02), "30Y": rate_walk(3.05, .025)})


F.yahoo = fake_yahoo
F.yahoo_long = fake_yahoo_long
F.fred = fake_fred
F.ecos = fake_ecos
F.jgb = fake_jgb
F.get = fake_get
F.ff_raw = fake_ff
F.fred_release_dates = fake_rel
F.nasdaq_earnings = fake_nasdaq
F.kind_earnings = fake_kind
F.brazil_10y = lambda: (rate_walk(13.4, 0.08), "NTN-F 근사(Tesouro Direto)")
F.us_holdings = lambda t: [{"name": n, "symbol": n2, "weight": w} for n, n2, w in
                           zip(["NVIDIA Corp", "Microsoft Corp", "Apple Inc", "Broadcom Inc", "Oracle Corp"],
                               ["NVDA", "MSFT", "AAPL", "AVGO", "ORCL"], [14.2, 12.8, 11.9, 5.1, 3.4])]
F.kr_holdings = lambda c: [{"name": n, "symbol": cd, "weight": w} for n, cd, w in
                           zip(["삼성전자", "SK하이닉스", "한미반도체", "리노공업", "이수페타시스"],
                               ["005930", "000660", "042700", "058470", "007660"], [24.1, 21.3, 6.2, 4.4, 3.9])]
T0 = F.TODAY

def exports():
    items = []
    for name, codes in F.C.EXPORT_ITEMS:
        lv = rng.uniform(800, 14000) if name != "반도체" else 15500
        m = pd.date_range(end=pd.Timestamp(T0).replace(day=1) - pd.Timedelta(days=1), periods=25, freq="MS")
        s = pd.Series(lv * np.cumprod(1 + rng.normal(0.006, 0.05, 25)), index=m)
        items.append({"name": name, "hs": ", ".join(codes), "month": m[-1].strftime("%Y-%m"),
                      "value": round(s.iloc[-1]), "yoy": round((s.iloc[-1] / s.iloc[-13] - 1) * 100, 1),
                      "series": [[d.strftime("%Y-%m"), round(v)] for d, v in s.items()]})
    items.sort(key=lambda x: -x["value"])
    return {"unit": "백만 달러", "items": items, "note": "샘플 데이터"}


F.build_exports = exports


def news():
    heads = {
        "국내 증시": ["코스피, 외국인 순매수에 2,650선 회복", "반도체주 강세…SK하이닉스 신고가", "코스닥 바이오 약세 지속"],
        "미국·해외 증시": ["뉴욕증시, CPI 앞두고 혼조 마감", "엔비디아 실적 기대에 나스닥 상승", "日 닛케이 3일 연속 하락"],
        "금리·통화정책": ["연준 12월 인하 확률 70%대로 상승", "국고채 10년물 금리 2.8%대 하락", "한은 총재 \"환율 변동성 경계\""],
        "환율": ["원·달러 환율 1,390원대 등락", "엔화 강세 전환…BOJ 인상 기대", "달러인덱스 106 하회"],
        "원자재·코인": ["국제유가, OPEC+ 감산 연장에 상승", "금값 온스당 2,700달러 돌파", "비트코인 9만8천달러 횡보"],
        "경제지표·정책": ["11월 수출 7% 증가…반도체 역대 최대", "美 고용 예상 상회, 실업률 4.2%", "소비자물가 2%대 초반 안정"],
    }
    outlets = ["연합뉴스", "한국경제", "매일경제", "머니투데이", "이데일리", "서울경제", "조선비즈", "뉴스1", "헤럴드경제"]
    cats = []
    for cat, hs in heads.items():
        cl = []
        for i, h in enumerate(hs):
            n = 9 - i * 3
            cl.append({"title": h, "link": "https://news.google.com/", "count": n + 2, "outlets": n,
                       "sources": outlets[:min(n, 6)], "latest": f"{T0:%m/%d} 0{8 - i}:30",
                       "related": [{"title": h + " (관련 기사)", "link": "https://news.google.com/", "source": outlets[1]}]})
        cats.append({"name": cat, "clusters": cl})
    return cats


F.build_news = news

if __name__ == "__main__":
    F.main()
    p = F.OUT
    d = json.loads(p.read_text("utf-8"))
    d["sample"] = True
    d["errors"] = []
    p.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), "utf-8")
    F.CAL_STORE.write_text("{}", "utf-8")
    print("sample written", p.stat().st_size // 1024, "KB")
