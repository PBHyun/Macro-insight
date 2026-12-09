# Macro Insight

매크로 시황 대시보드입니다. GitHub Actions가 하루 두 번(평일 08:40, 18:40 KST) 데이터를 모아 `docs/data/market.json`을 갱신하고, GitHub Pages가 `docs/` 폴더를 웹페이지로 보여줍니다. 서버나 비용은 필요 없습니다.

탭 구성: 주요 이슈 · 금리 · 환율 · 주식·원자재·코인 · 섹터 · 시장 심리 · 주요 일정 · 경제지표 · 품목별 수출 (국내주식 종목 스크리너 없음)

---

## 1. 저장소

`PBHyun/Macro-insight` (공개). `scripts/`, `config/`, 워크플로 파일이 바뀌면 데이터 수집이 바로 한 번 실행됩니다.

## 2. 인증키 등록 (선택이지만 권장)

키가 없어도 나머지 탭은 동작하고, 해당 항목만 비어 있습니다.

| 키 이름 | 쓰는 곳 | 발급처 |
|---|---|---|
| `ECOS_API_KEY` | 국고채 3·10·30년, 한국 CPI, 한-미 금리차, 티커바 국고 10Y | 한국은행 ECOS Open API (ecos.bok.or.kr → 인증키 신청, 즉시 발급) |
| `DATA_GO_KR_KEY` | 품목별 수출 | 공공데이터포털(data.go.kr) → "관세청_품목별 수출입실적" 활용신청 → **일반 인증키(Decoding)** |

등록 위치: 저장소 **Settings → Secrets and variables → Actions → New repository secret**

## 3. 자동 실행 켜기

1. **Settings → Actions → General → Workflow permissions** → **Read and write permissions** 선택 → Save.
2. **Actions** 탭 → (처음이면 "I understand… enable" 버튼) → 왼쪽 **데이터 업데이트** → **Run workflow**. 5~10분 뒤 초록 체크가 뜨면 성공.

## 4. 웹페이지 켜기

**Settings → Pages → Build and deployment → Source: Deploy from a branch → Branch: `main` / 폴더 `/docs` → Save.**

1~2분 뒤 `https://pbhyun.github.io/Macro-insight/` 에서 열립니다. 휴대폰 홈 화면에 추가해 두면 앱처럼 쓸 수 있습니다.

처음 올린 직후에는 **샘플 데이터**(노란 배너 표시)가 보이고, 3단계의 첫 실행이 끝나면 실제 시세로 바뀝니다.

---

## 항목 바꾸기

- 종목·지표 목록: `scripts/config.py` (티커바, 환율, 자산, 섹터 ETF, FRED 지표, 수출 HS코드, 뉴스 검색어)
- 한국 일정(금통위, 국내 실적 등): `config/kr_events.json` 에 `{"date":"YYYY-MM-DD","time":"10:00","title":"..."}` 형식으로 추가
- 실행 시각: `.github/workflows/update.yml` 의 cron (UTC 기준, 한국시간 −9시간)

## 데이터 출처

| 탭 | 출처 |
|---|---|
| 금리 | 한국은행 ECOS(국고채), FRED(미 국채), 일본 재무성 CSV(JGB), 브라질 Tesouro Direto(NTN-F 중 만기 10년에 가장 가까운 종목; 실패 시 FRED 월간 장기금리) |
| 환율·주식·원자재·코인·섹터 | Yahoo Finance (yfinance) |
| 섹터 보유종목 | 미국: Yahoo Finance, 한국: 네이버 증권 모바일 |
| 시장 심리 | VIX(Yahoo), CNN Fear & Greed, alternative.me, 한국 지수는 KOSPI로 **자체 산출** |
| 주요 일정 | ForexFactory(이번 주·다음 주; 지난주는 저장분 누적), 관세청 발표일 규칙, Nasdaq 실적 캘린더 |
| 경제지표 | FRED, 한국은행 ECOS(한국 CPI), 브라질 중앙은행 SGS(IPCA 12개월) |
| 수출 | 관세청 품목별 수출입실적(공공데이터포털), HS 4단위 합산 |
| 주요 이슈 | Google News RSS (24시간, 제목 유사도로 묶음) |

## 알아둘 점

- 실행이 실패한 섹션은 직전 값을 유지하고 화면 상단에 표시됩니다. 원인은 페이지 맨 아래 **수집 로그** 또는 Actions 실행 기록에서 볼 수 있습니다.
- 한국 공포·탐욕 지수는 원본 대시보드가 쓰는 외부 지수(StockHub)가 아니라 KOSPI 모멘텀·52주 위치·상승일 비율·변동성·금 대비 성과의 1년 백분위 평균으로 직접 계산한 값입니다.
- 수출 탭은 HS 4단위 합산 근사치라 산업부 MTI 품목 기준 발표치와 다를 수 있고, 관세청 10일 잠정치는 API가 없어 '주요 일정'에 발표일만 표시합니다.
- CNN·Nasdaq·네이버 같은 비공식 엔드포인트는 예고 없이 바뀔 수 있습니다.
- 개인 참고용이며 투자 권유가 아닙니다.

## 로컬에서 미리 보기

```bash
pip install -r requirements.txt
python scripts/fetch_data.py        # 실제 데이터 수집
python scripts/make_sample.py       # 또는 샘플 데이터 생성
cd docs && python -m http.server 8000   # http://localhost:8000
```
