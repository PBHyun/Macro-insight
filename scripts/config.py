"""대시보드에 표시할 종목·지표 목록.

여기만 고치면 화면에 나오는 항목을 바꿀 수 있습니다.
야후 티커는 https://finance.yahoo.com 에서 검색해 확인하세요.
국내 ETF는 '종목코드.KS' 형식입니다.
"""

# ── 상단 티커 바 ──────────────────────────────────────────────
TICKER_BAR = [
    # (표시명, 소스, 키)  소스: yahoo / rate
    ("코스피", "yahoo", "^KS11"),
    ("코스닥", "yahoo", "^KQ11"),
    ("S&P 500", "yahoo", "^GSPC"),
    ("나스닥", "yahoo", "^IXIC"),
    ("원/달러", "yahoo", "KRW=X"),
    ("원/100엔", "yahoo", "JPYKRW=X"),
    ("국고 10Y", "rate", "KR10Y"),
    ("美 10Y", "rate", "US10Y"),
    ("VIX", "yahoo", "^VIX"),
    ("WTI", "yahoo", "CL=F"),
    ("금", "yahoo", "GC=F"),
    ("비트코인", "yahoo", "BTC-USD"),
]

# ── 환율 ─────────────────────────────────────────────────────
FX = [
    # (표시명, 야후티커, 배수)  원/100엔은 100배
    ("원/달러", "KRW=X", 1),
    ("원/100엔", "JPYKRW=X", 100),
    ("원/유로", "EURKRW=X", 1),
    ("원/위안", "CNYKRW=X", 1),
    ("원/헤알", "BRLKRW=X", 1),
    ("달러인덱스", "DX-Y.NYB", 1),
]

# ── 주식·원자재·코인 ─────────────────────────────────────────
ASSETS = [
    ("국내 주식", [("코스피", "^KS11"), ("코스닥", "^KQ11")]),
    ("해외 주식", [("S&P 500", "^GSPC"), ("나스닥 종합", "^IXIC"), ("다우", "^DJI"),
                 ("닛케이 225", "^N225"), ("상해종합", "000001.SS"), ("항셍", "^HSI"),
                 ("유로스톡스 50", "^STOXX50E")]),
    ("원자재", [("WTI", "CL=F"), ("브렌트", "BZ=F"), ("금", "GC=F"), ("은", "SI=F"),
              ("구리", "HG=F"), ("천연가스", "NG=F")]),
    ("코인", [("비트코인", "BTC-USD"), ("이더리움", "ETH-USD")]),
]

# ── 섹터 ETF ─────────────────────────────────────────────────
US_SECTORS = [
    ("SPY", "S&P 500"), ("XLK", "기술"), ("SMH", "반도체"), ("XLC", "커뮤니케이션"),
    ("XLY", "임의소비재"), ("XLP", "필수소비재"), ("XLE", "에너지"), ("XLF", "금융"),
    ("XLV", "헬스케어"), ("XLI", "산업재"), ("XLB", "소재"), ("XLRE", "부동산"),
    ("XLU", "유틸리티"),
]
KR_SECTORS = [  # 표시명은 참고용 — 화면에는 실제 ETF 상품명도 함께 표시됨
    ("069500", "KODEX 200"), ("091160", "반도체"), ("266370", "IT하드웨어"), ("266360", "IT소프트웨어"),
    ("305720", "2차전지"), ("091180", "자동차"), ("102960", "조선"), ("449450", "방산"),
    ("139230", "중공업"), ("091170", "은행"), ("102970", "증권"), ("140700", "보험"),
    ("117700", "건설"), ("117680", "철강"), ("117460", "에너지화학"), ("266420", "헬스케어"),
    ("244580", "바이오"), ("228790", "화장품"), ("300950", "게임"), ("266390", "경기소비재"),
    ("266410", "필수소비재"), ("140710", "운송"),
]

# ── 미국 금리 (FRED 시리즈) ─────────────────────────────────
US_RATES = [("美 3년", "DGS3"), ("美 10년", "DGS10"), ("美 30년", "DGS30")]

# ── 한국 금리 (한국은행 ECOS 817Y002 시장금리-일별) ──────────
KR_RATES = [("국고 3년", "010200000"), ("국고 10년", "010210000"), ("국고 30년", "010230000")]

# ── 일본 국채 (재무성 CSV 열 이름) ──────────────────────────
JP_RATES = [("JGB 3년", "3Y"), ("JGB 10년", "10Y"), ("JGB 30년", "30Y")]

# ── 경제지표 ────────────────────────────────────────────────
# key, 표시명, FRED 시리즈, 계산(yoy 전년비 / mom 전월비 / diff 전월 대비 증감 / level 그대로 / k 천 단위),
# 해석 유형, 판단 기준폭, 목표치, 단위, 소수, 주기(M 월 / W 주 / Q 분기 / D 일)
#  해석 유형: infl 물가 / lab_pos 고용(오르면 고용 개선) / lab_neg 고용(오르면 고용 악화)
#            growth 경기 / bei 기대인플레 / curve 장단기차 / kr_infl 한국 물가 / br_infl 브라질 물가
#  판단 기준폭: 최근값이 '직전 3회 평균'(주간은 직전 4주 평균, 일간은 1개월 전)보다 이만큼 이상 다르면 방향 판단
US_MACRO = [
    ("US_CPI", "美 소비자물가 (전년비)", "CPIAUCSL", "yoy", "infl", 0.1, 2.0, "%", 1, "M"),
    ("US_CCPI", "美 근원 CPI (전년비)", "CPILFESL", "yoy", "infl", 0.1, 2.0, "%", 1, "M"),
    ("US_PPI", "美 생산자물가 (전년비)", "PPIFIS", "yoy", "infl", 0.2, None, "%", 1, "M"),
    ("US_CPCE", "美 근원 PCE 물가 (전년비)", "PCEPILFE", "yoy", "infl", 0.1, 2.0, "%", 1, "M"),
    ("US_NFP", "美 비농업 고용 (전월대비)", "PAYEMS", "diff", "lab_pos", 30, None, "천명", 0, "M"),
    ("US_UR", "美 실업률", "UNRATE", "level", "lab_neg", 0.1, None, "%", 1, "M"),
    ("US_RS", "美 소매판매 (전월비)", "RSAFS", "mom", "growth", 0.3, None, "%", 1, "M"),
    ("US_AHE", "美 시간당 임금 (전년비)", "CES0500000003", "yoy", "infl", 0.1, None, "%", 1, "M"),
    ("US_CLAIMS", "美 신규 실업수당 청구 (주간)", "ICSA", "k", "lab_neg", 5, None, "천건", 0, "W"),
    ("US_JOLTS", "美 구인건수 (JOLTS)", "JTSJOL", "k", "lab_pos", 0.15, None, "백만건", 2, "M"),
    ("US_GDP", "美 실질 GDP (전기비 연율)", "A191RL1Q225SBEA", "level", "growth", 0.5, None, "%", 1, "Q"),
    ("US_IP", "美 산업생산 (전년비)", "INDPRO", "yoy", "growth", 0.3, None, "%", 1, "M"),
    ("US_UMC", "美 미시간대 소비심리", "UMCSENT", "level", "growth", 1.5, None, "pt", 1, "M"),
    ("US_BEI", "美 10년 기대인플레이션 (BEI)", "T10YIE", "level", "bei", 0.05, None, "%", 2, "D"),
    ("US_CURVE", "美 장단기 금리차 (10년-2년)", "T10Y2Y", "level", "curve", 0.05, None, "%p", 2, "D"),
]
# 다음 발표일(FRED 발표 일정 이름의 일부, 미 동부시간)과 시장 예상치(ForexFactory 제목, 계산 방식)
#  예상치 방식: direct 그대로 / mm 전월비 예상으로 전년비를 추정
MACRO_NEXT = {
    "US_CPI": ("Consumer Price Index", "08:30", [("CPI y/y", "direct"), ("CPI m/m", "mm")]),
    "US_CCPI": ("Consumer Price Index", "08:30", [("Core CPI y/y", "direct"), ("Core CPI m/m", "mm")]),
    "US_PPI": ("Producer Price Index", "08:30", [("PPI y/y", "direct"), ("PPI m/m", "mm")]),
    "US_CPCE": ("Personal Income and Outlays", "08:30", [("Core PCE Price Index y/y", "direct"), ("Core PCE Price Index m/m", "mm")]),
    "US_NFP": ("Employment Situation", "08:30", [("Non-Farm Employment Change", "direct")]),
    "US_UR": ("Employment Situation", "08:30", [("Unemployment Rate", "direct")]),
    "US_AHE": ("Employment Situation", "08:30", [("Average Hourly Earnings y/y", "direct"), ("Average Hourly Earnings m/m", "mm")]),
    "US_RS": ("Advance Monthly Sales for Retail", "08:30", [("Retail Sales m/m", "direct")]),
    "US_CLAIMS": ("Unemployment Insurance Weekly Claims", "08:30", [("Unemployment Claims", "direct")]),
    "US_JOLTS": ("Job Openings and Labor Turnover", "10:00", [("JOLTS Job Openings", "direct")]),
    "US_GDP": ("Gross Domestic Product", "08:30", [("Advance GDP q/q", "direct"), ("Prelim GDP q/q", "direct"), ("Final GDP q/q", "direct")]),
    "US_IP": ("Industrial Production", "09:15", [("Industrial Production m/m", "mm")]),
    "US_UMC": ("Surveys of Consumers", "10:00", [("Prelim UoM Consumer Sentiment", "direct"), ("Revised UoM Consumer Sentiment", "direct")]),
}
# FOMC 정책결정일(미 동부시간 14:00 발표 → 한국시간 다음날 새벽). 연준 발표 일정 확인 후 추가
#  2027년은 연준의 2026-11-12 수정 일정 기준(10월 26~27일 회의는 전략 논의 전용이라 금리 결정 없음)
FOMC_DATES = ["2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
              "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-11-17"]

# ── 품목별 수출 (관세청 HS 4단위, 근사 매핑) ────────────────
EXPORT_ITEMS = [
    ("반도체", ["8542", "8541"]),
    ("자동차", ["8703"]),
    ("석유제품", ["2710"]),
    ("선박", ["8901"]),
    ("자동차부품", ["8708"]),
    ("디스플레이", ["8524"]),
    ("무선통신기기", ["8517"]),
    ("이차전지", ["8507"]),
    ("합성수지", ["3901", "3902", "3903", "3907"]),
    ("화장품", ["3304"]),
    ("철강판", ["7208", "7209", "7210"]),
    ("컴퓨터·SSD", ["8471"]),
]

# ── 주요 이슈 (구글 뉴스 검색어) ────────────────────────────
NEWS_QUERIES = [
    ("국내 증시", "코스피 OR 코스닥"),
    ("미국·해외 증시", "뉴욕증시 OR 나스닥 OR 다우지수"),
    ("금리·통화정책", "연준 OR 기준금리 OR 국채금리"),
    ("환율", "원달러 환율 OR 엔화 OR 달러"),
    ("원자재·코인", "국제유가 OR 금값 OR 비트코인"),
    ("경제지표·정책", "소비자물가 OR 고용지표 OR 수출 OR 경기"),
]

# ── 미국 실적 일정: 시가총액 하한 (달러) ────────────────────
EARNINGS_MIN_MCAP = 30_000_000_000
EARNINGS_DAYS = 21          # 실적 일정 조회 기간(일)
