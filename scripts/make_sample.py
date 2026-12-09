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
    m = pd.date_range(end=pd.Timestamp(F.TODAY), periods=96, freq="MS")
    base = {"CPIAUCSL": 320, "CPILFESL": 325, "PPIFIS": 148, "PCEPILFE": 125, "PAYEMS": 159500,
            "RSAFS": 725000, "CES0500000003": 36.2, "INDPRO": 103, "JTSJOL": 7600}
    if sid in base:
        g = 1 + rng.normal(0.0024, 0.0015, len(m))
        s = pd.Series(np.cumprod(g), index=m)
        return s / s.iloc[-1] * base[sid]
    lv = {"UNRATE": 4.2, "UMCSENT": 71, "T10YIE": 2.3, "T10Y2Y": 0.35, "A191RL1Q225SBEA": 2.4,
          "IRLTLT01BRM156N": 13.2}
    if sid == "ICSA":
        w = pd.date_range(end=pd.Timestamp(F.TODAY), periods=300, freq="W-SAT")
        return pd.Series(225000 + rng.normal(0, 9000, len(w)), index=w)
    if sid in ("T10YIE", "T10Y2Y"):
        return rate_walk(lv[sid], 0.02)
    return pd.Series(lv.get(sid, 50) + np.cumsum(rng.normal(0, .15, len(m))) * .3, index=m)


def fake_ecos(stat, cycle, item, start, end):
    if stat == "901Y009":
        m = pd.date_range(end=pd.Timestamp(F.TODAY), periods=96, freq="MS")
        s = pd.Series(np.cumprod(1 + rng.normal(0.0018, 0.002, len(m))), index=m)
        return s / s.iloc[-1] * 116
    return rate_walk(RATE_LV[item])


def fake_jgb():
    return pd.DataFrame({"3Y": rate_walk(0.92, .015), "10Y": rate_walk(1.62, .02), "30Y": rate_walk(3.05, .025)})


F.yahoo = fake_yahoo
F.fred = fake_fred
F.ecos = fake_ecos
F.jgb = fake_jgb
F.brazil_10y = lambda: (rate_walk(13.4, 0.08), "NTN-F 근사(Tesouro Direto)")
F.us_holdings = lambda t: [{"name": n, "symbol": n[:4].upper(), "weight": w} for n, w in
                           zip(["NVIDIA", "Microsoft", "Apple", "Broadcom", "Oracle"], [14.2, 12.8, 11.9, 5.1, 3.4])]
F.kr_holdings = lambda c: [{"name": n, "symbol": "", "weight": w} for n, w in
                           zip(["삼성전자", "SK하이닉스", "한미반도체", "리노공업", "이수페타시스"], [24.1, 21.3, 6.2, 4.4, 3.9])]

T0 = F.TODAY


def fake_cnn_and_more():
    rows = []
    for name, lv in (("CNN 공포·탐욕 (미국)", 48), ("크립토 공포·탐욕", 38)):
        s = pd.Series(np.clip(lv + np.cumsum(rng.normal(0, 3, 370)) * .4, 5, 95),
                      index=pd.date_range(end=pd.Timestamp(T0), periods=370))
        v = s.values
        rows.append({"name": name, "note": "샘플", "now": round(v[-1]), "prev": round(v[-2]),
                     "w1": round(v[-8]), "m1": round(v[-31]), "y1": round(v[0]),
                     "label": F.label_fg(v[-1]), "series": F.series_points(s, 370, 0)})
    return rows


_orig_sent = F.build_sentiment


def sentiment():
    real = _orig_sent()  # VIX + 한국 F&G 는 계산 로직 그대로
    extra = fake_cnn_and_more()
    return [real[0], extra[0], *real[1:], extra[1]]


F.build_sentiment = sentiment


def calendar():
    start = T0 - timedelta(days=T0.weekday() + 7)
    ev = []
    sample = [(0, "21:30", "미국", "신규 실업수당 청구 (Unemployment Claims)", "High", "225K", "221K"),
              (2, "22:30", "미국", "소비자물가(CPI) (CPI m/m)", "High", "0.3%", "0.2%"),
              (3, "22:30", "미국", "생산자물가(PPI) (PPI m/m)", "High", "0.2%", "0.4%"),
              (8, "22:30", "미국", "소매판매 (Retail Sales m/m)", "High", "0.4%", "0.1%"),
              (9, "04:00", "미국", "FOMC 기준금리 결정 (Federal Funds Rate)", "High", "3.50%", "3.75%"),
              (9, "04:30", "미국", "FOMC 기자회견 (FOMC Press Conference)", "High", None, None),
              (10, "12:00", "일본", "일본은행 금리 결정 (BOJ Policy Rate)", "High", "0.75%", "0.50%"),
              (11, "00:00", "미국", "미시간대 소비심리(예비) (Prelim UoM Consumer Sentiment)", "Medium", "72.0", "71.0"),
              (16, "22:30", "미국", "근원 PCE 물가 (Core PCE Price Index m/m)", "High", "0.2%", "0.3%"),
              (16, "22:30", "미국", "GDP (Final GDP q/q)", "Medium", "2.8%", "2.8%")]
    for d, t, c, title, imp, fc, pv in sample:
        dd = start + timedelta(days=d)
        ev.append({"date": dd.isoformat(), "time": t, "country": c, "title": title, "impact": imp,
                   "forecast": fc, "previous": pv, "actual": ("0.3%" if dd < T0 and fc else None)})
    ev += F.kr_export_dates(start, start + timedelta(days=20))
    ev.append({"date": (start + timedelta(days=15)).isoformat(), "time": "10:00", "country": "한국",
               "title": "한국은행 금통위 (예시: config/kr_events.json 에 직접 입력)", "impact": "High"})
    ev.sort(key=lambda e: (e["date"], e.get("time") or ""))
    earn = []
    for i, (sym, name, cap, eps, when) in enumerate([("AVGO", "Broadcom", 1600, "1.86", "장후"),
                                                     ("ORCL", "Oracle", 620, "1.64", "장후"),
                                                     ("ADBE", "Adobe", 160, "5.40", "장후"),
                                                     ("COST", "Costco", 420, "4.27", "장후"),
                                                     ("MU", "Micron", 230, "3.95", "장후"),
                                                     ("NKE", "Nike", 95, "0.38", "장후"),
                                                     ("FDX", "FedEx", 68, "4.02", "장후"),
                                                     ("ACN", "Accenture", 210, "3.73", "장전")]):
        earn.append({"date": (T0 + timedelta(days=1 + i)).isoformat(), "symbol": sym, "name": name,
                     "mcap": cap, "eps": eps, "lastEps": None, "when": when})
    return {"start": start.isoformat(), "end": (start + timedelta(days=20)).isoformat(), "events": ev, "earnings": earn}


F.build_calendar = calendar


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
