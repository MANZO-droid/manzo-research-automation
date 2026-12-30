# -*- coding: utf-8 -*-
"""
당일/주간 상승률 상위 10위 자동 수집 스크립트

무엇을 하나:
  1) 네이버 증권에서 당일 KOSPI+KOSDAQ 상승률 상위 종목 실시간 수집
  2) 종목별 OHLCV 120일치 → 이동평균·거래량비율 등 기술적 지표 계산
  3) 네이버 금융 뉴스 10개 이상 수집
  4) Groq(Llama 3.3 70B, 무료 API)로 상승이유·차트분석 작성
  5) Supabase(daily_gainers, volume_stocks)에 upsert → 사이트가 /api/top-gainers로 즉시 조회

사용법:
  python scripts/collect_gainers.py               # 인자 없이 실행 = 무인 자동 실행
                                                    #   krx_calendar.get_weekly_report_trigger()로
                                                    #   오늘 발행 여부와 daily/weekly 모드를 자동 결정.
                                                    #   (개장일 아니면 아무것도 안 하고 종료)
  python scripts/collect_gainers.py --date 2026-07-17          # 수동 지정(구버전 방식, 캘린더 미고려)
  python scripts/collect_gainers.py --mode weekly               # 주간 리포트 강제 실행(수동)

자동화:
  - GitHub Actions(.github/workflows/gainers-daily.yml)에서 인자 없이 매일 호출 →
    krx_calendar 기준으로 daily/weekly/스킵을 자동 결정 (Task 1 참고, AUTOMATION_NOTES.md).
  - 기존 Windows 작업 스케줄러(평일 4시 daily / 토요일 4시 weekly, 인자로 모드 강제)는
    GitHub Actions 전환 후 중복 실행 방지를 위해 비활성화 권장.

필요 환경변수 (.env.local):
  GROQ_API_KEY               (2026-08-01부로 무료 티어 유지를 위해 Anthropic Claude에서 교체됨)
  SUPABASE_URL                사이트가 쓰는 것과 동일한 Supabase 프로젝트
  SUPABASE_SERVICE_ROLE_KEY   RLS를 우회해 daily_gainers/volume_stocks에 쓰기 위한 서버 전용 키
                               (2026-08-01부로 stock-analysis-data.json 하드코딩 대신 이걸 사용)
"""
import argparse, html, os, re, sys, time
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree

from groq import Groq, RateLimitError, APIStatusError
import requests
from bs4 import BeautifulSoup

sys.stdout.reconfigure(encoding="utf-8")

# scripts/ 에서 한 단계 위가 이 저장소(리서치자동화)의 루트다. .env.local이 여기 있다.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from krx_calendar import is_trading_day, get_weekly_report_trigger  # noqa: E402
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": "https://finance.naver.com/",
}
GROQ_MODEL = "openai/gpt-oss-120b"
# 2026-09-29 추가: Groq 무료 티어는 모델별로 별도 일일 토큰 한도(TPD)를 두는데,
# 8/30 백필 작업 중 120b 모델의 TPD(20만 토큰)를 다 써서 전체가 멈춘 적이 있다
# (사람이 직접 20b로 바꿔 마무리함). 같은 상황이 정규 자동화·repair_issues.py
# 양쪽에서 또 벌어지면 여기서 자동으로 한 단계씩 내려가며 시도한다.
GROQ_FALLBACK_MODELS = ["openai/gpt-oss-20b"]
# 2026-08-17: llama-3.3-70b-versatile이 Groq에서 완전히 단종됨(404
# model_not_found - 08-15까지는 정상 동작 확인, 그 사이 어느 시점에
# 단종된 것으로 추정). openai/gpt-oss-120b로 교체 - reasoning 모델이라
# 응답에 내부 추론 과정이 별도 필드(message.reasoning)로 분리되어 나오고
# message.content엔 최종 답만 깔끔하게 들어와 기존 파싱 로직이 그대로
# 통한다(실제 확인함). 단, 추론 토큰을 먼저 소모하므로 max_tokens을
# 1024→3000으로 올림(안 그러면 추론만 하다 답을 못 내고 끊길 수 있음).
KST = timezone(timedelta(hours=9))

# ─── Top10 제외 대상 판별 (우선주·ETF·ETN / 관리종목·정리매매는 확인 필요) ────────

_ETF_TICKER_CACHE: set | None = None


def _get_etf_tickers() -> set:
    """네이버 ETF 목록 API에서 ETF 종목코드 전체를 가져와 캐시한다 (로그인 불필요)."""
    global _ETF_TICKER_CACHE
    if _ETF_TICKER_CACHE is not None:
        return _ETF_TICKER_CACHE
    try:
        r = requests.get(
            "https://finance.naver.com/api/sise/etfItemList.nhn",
            headers=HEADERS, timeout=15,
        )
        items = r.json().get("result", {}).get("etfItemList", [])
        _ETF_TICKER_CACHE = {item["itemcode"] for item in items}
    except Exception as e:
        print(f"  [ETF 목록 수집 오류] {e}")
        _ETF_TICKER_CACHE = set()
    return _ETF_TICKER_CACHE


_ADMIN_ISSUE_CACHE: dict[str, dict] = {}  # base_dd(YYYYMMDD) -> {name: reason}
_ADMIN_ISSUE_LIST_CACHE: list[dict] | None = None  # KIND 관리종목 현황 원본 목록(이름 기준)


_ADMIN_ISSUE_PAGE_SIZE = 100
_ADMIN_ISSUE_MAX_PAGES = 30  # 무한 반복 방지(3,000건)
_ADMIN_ISSUE_RETRY_WAITS = (5, 15, 45)  # 초


def _request_admin_issue_list() -> tuple[list[dict], str]:
    """KIND 목록을 처음부터 끝까지 한 번 읽는다. (목록, 문제 설명)을 돌려주며, 정상이면 설명은 ""."""
    result: list = []
    seen: set = set()
    total = None
    status = None
    body = ""
    page = 0
    for page in range(1, _ADMIN_ISSUE_MAX_PAGES + 1):
        data = {
            "method": "searchAdminIssueSub", "currentPageSize": str(_ADMIN_ISSUE_PAGE_SIZE),
            "pageIndex": str(page), "orderMode": "1", "orderStat": "D", "searchMode": "1",
            "searchCodeType": "", "searchCorpName": "", "forward": "adminissue_sub",
            "paxreq": "", "outsvcno": "", "marketType": "", "repIsuSrtCd": "",
        }
        try:
            r = requests.post(
                "https://kind.krx.co.kr/investwarn/adminissue.do",
                data=data, headers=HEADERS, timeout=20,
            )
        except Exception as e:
            return result, f"{page}쪽 접속 오류: {type(e).__name__}: {e}"
        status, body = r.status_code, r.text
        rows = re.findall(
            r'<tr>\s*<td class="first">(.*?)</td>\s*<td class="txc">(.*?)</td>\s*<td>(.*?)</td>\s*</tr>',
            body, re.S,
        )
        m = re.search(r"전체\s*<em>\s*([\d,]+)\s*</em>\s*건", body)
        if m:
            total = int(m.group(1).replace(",", ""))
        new = 0
        for name_html, date, reason in rows:
            name = html.unescape(re.sub(r"<[^>]+>", "", name_html)).strip()
            item = {"name": name, "date": date.strip(), "reason": reason.strip()}
            key = (item["name"], item["date"], item["reason"])
            if key not in seen:  # KIND는 끝 쪽을 넘기면 마지막 쪽을 반복한다
                seen.add(key)
                result.append(item)
                new += 1
        if len(rows) < _ADMIN_ISSUE_PAGE_SIZE or not new:
            break

    # 50건 미만이면 의심(정상 응답은 항상 100건 이상). 전체 건수보다 적으면 중간 쪽이 빠진 것.
    if len(result) >= 50 and (total is None or len(result) >= total):
        return result, ""
    snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).strip()[:200]
    return result, (f"{page}쪽까지 {len(result)}건(전체 표시 {total}) - 상태 {status}, "
                    f"응답 길이 {len(body)}, 본문 앞부분: {snippet!r}")


def _fetch_admin_issue_list() -> list[dict]:
    """KIND(kind.krx.co.kr) 관리종목 현황 조회 화면에서 전체 목록을 가져온다.
    [{"name": 종목명, "date": "YYYY-MM-DD"(지정일), "reason": 지정사유}, ...].

    2026-08-30 교체 - 기존엔 KRX Open API(stk/ksq_isu_base_info)의 SECT_TP_NM
    필드로 판별했는데, 회장님이 SHD(001770)가 8/14·18·19 Top10에 관리종목인
    채로 계속 섞여 있는 걸 지적해 직접 그 API를 호출해보니 SECT_TP_NM이 항상
    빈 문자열이었다 - 애초에 이 필드가 관리종목 지정 여부를 담고 있지 않음
    (2026-08-02 도입 이후 한 번도 걸러진 적이 없었다는 뜻). KIND의 관리종목
    현황 화면(POST adminissue.do, method=searchAdminIssueSub)이 실제 지정
    현황을 준다는 걸 확인해 이걸로 교체 - 이 화면은 종목코드가 아니라
    종목명만 주므로 이름으로 대조한다(관리종목은 사실상 다 보통주라 이름
    충돌 위험은 낮음).

    2026-12-31 수정: 기존엔 100건씩 2쪽(200건)만 읽어, 220건이 되자 지정일이 오래된
    20건이 걸러지지 않았다. 지금은 화면의 "전체 N건"만큼 끝까지 읽는다. 다 못 읽으면
    재시도하고, 그래도 안 되면 진단을 로그에 남긴 뒤 저장해둔 목록을 쓴다.

    ⚠ 이 화면은 "현재" 지정된 종목만 보여준다 - 과거 특정 날짜엔 관리종목
    이었다가 지금은 해제된 종목은 여기 안 잡힌다(기존 방식도 같은 한계였음).
    """
    global _ADMIN_ISSUE_LIST_CACHE
    if _ADMIN_ISSUE_LIST_CACHE is not None:
        return _ADMIN_ISSUE_LIST_CACHE

    result, problem = _request_admin_issue_list()
    for wait in _ADMIN_ISSUE_RETRY_WAITS:
        if not problem:
            break
        print(f"  [관리종목 목록 재시도] {wait}초 뒤 - {problem}")
        time.sleep(wait)
        result, problem = _request_admin_issue_list()

    # 2026-09-29 추가: KIND 접속 자체가 막히거나(네트워크·차단) 페이지 구조가 또
    # 바뀌면 result가 빈 리스트가 되는데, 그걸 그대로 쓰면 "관리종목 없음"으로
    # 오인되어 이 필터가 또 조용히 무력화된다(8/14~8/19 SHD 사고와 같은 유형).
    # GitHub Actions는 매번 새 컨테이너라 로컬 캐시가 못 버티므로, Supabase에
    # 마지막 성공 목록을 저장해두고 실패 시 그걸로 대체한다(값을 지어내지
    # 않고, "며칠 전 목록"이라는 걸 로그로 명확히 남긴다).
    if not problem:
        _save_admin_issue_cache(result)
    else:
        print(f"  [관리종목 목록 조회 오류] {problem}")
        cached, fetched_at = _load_admin_issue_cache()
        if cached:
            print(f"  [관리종목 목록 대체] KIND 조회 실패 - {fetched_at} 캐시({len(cached)}건)로 대체합니다")
            result = cached
        else:
            print("  [관리종목 목록 대체 실패] 캐시도 없습니다 - 이번 실행은 관리종목 필터가 비활성 상태입니다")

    _ADMIN_ISSUE_LIST_CACHE = result
    return result


def _save_admin_issue_cache(data: list[dict]):
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        return
    try:
        r = requests.post(
            f"{url}/rest/v1/admin_issue_cache?on_conflict=id",
            headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
                     "Prefer": "resolution=merge-duplicates,return=minimal"},
            json=[{"id": 1, "data": data, "fetched_at": datetime.now(KST).isoformat()}],
            timeout=15,
        )
        r.raise_for_status()
    except Exception as e:
        print(f"  [관리종목 캐시 저장 오류] {e}")


def _load_admin_issue_cache() -> tuple[list[dict], str | None]:
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        return [], None
    try:
        r = requests.get(
            f"{url}/rest/v1/admin_issue_cache?id=eq.1&select=data,fetched_at",
            headers={"apikey": key, "Authorization": f"Bearer {key}"}, timeout=15,
        )
        rows = r.json()
        if rows:
            return rows[0]["data"], rows[0]["fetched_at"]
    except Exception as e:
        print(f"  [관리종목 캐시 조회 오류] {e}")
    return [], None


def _get_admin_issue_tickers(base_dd: str) -> dict:
    """base_dd(YYYYMMDD) 시점에 이미 관리종목으로 지정돼 있던 종목을
    {종목명: 사유} 로 반환한다(지정일 <= base_dd인 것만)."""
    global _ADMIN_ISSUE_CACHE
    if base_dd in _ADMIN_ISSUE_CACHE:
        return _ADMIN_ISSUE_CACHE[base_dd]
    base_date_str = f"{base_dd[:4]}-{base_dd[4:6]}-{base_dd[6:]}"
    result = {
        item["name"]: "관리종목"
        for item in _fetch_admin_issue_list()
        if item["date"] <= base_date_str
    }
    _ADMIN_ISSUE_CACHE[base_dd] = result
    return result


def classify_excluded(ticker: str, name: str, base_dd: str | None = None) -> str | None:
    """Top10에서 제외해야 하면 사유 문자열, 포함해도 되면 None을 반환한다.

    확인된 사실: ETN은 상품명에 항상 "ETN"이 포함되고, 우선주는 종목명이
    (숫자)우(B)로 끝나는 KRX 표기 관례를 따른다(예: 진흥기업2우B, 전환우선주는
    끝에 "(전환)"이 더 붙기도 하고(CJ4우(전환)), 재발행분은 우B/우C처럼 알파벳이
    붙는다(아모레퍼시픽홀딩스3우C) - 2026-12-29 정규식을 \\d*우(\\(...\\))?[A-Z]?$로
    넓혀 모두 포괄). 스팩(기업인수목적회사)은 이름에 "스팩" 또는 "기업인수목적"이
    들어간다(엔에이치스팩32호, 에스케이증권제14호기업인수목적 - 2026-12-29 추가,
    그 전까지는 스팩의 KRX 코드가 숫자+영문 혼합이라 다른 이유로 우연히 걸러지고
    있었을 뿐 이 함수가 직접 판별하지는 않았다). ETF는 브랜드명(KODEX/TIGER 등)만으로
    이름에서 판별할 수 없어 네이버 ETF 목록 API로 종목코드를 직접 대조한다. 관리종목은
    KIND 관리종목 현황 화면(_get_admin_issue_tickers, 종목명 기준)으로 판별한다.
    리츠는 종목명이 항상 "리츠"로 끝나는 KRX 표기 관례로 판별한다(예: 마스턴프리미어리츠,
    SK리츠 - 2026-08-04 추가, 재무정보 표(기업실적분석)가 없어 데이터가 항상
    비는 문제가 있어 회장님이 제외 요청).

    주의(2026-12-29): 코스닥 신규상장·코넥스 이전상장 종목 중 일부는 KRX가
    6자리 숫자가 아닌 숫자+영문 혼합 코드(예: 0158J0 "제논")를 부여한다.
    fetch_top_gainers()가 예전엔 `ticker.isdigit()`로 이런 코드를 통째로
    걸러내던 바람에, 정상적인 신규상장 보통주가 상승률이 높아도 Top10에서
    조용히 빠지는 문제가 있었다(회장님이 "제논" 사례로 발견). 그 필터를
    6자 길이 확인으로 완화했으므로, 이 함수가 ETF/우선주/스팩/리츠/관리종목을
    이름 기준으로 정확히 잡아내는 것이 더 중요해졌다 - ticker 형식에 기대지 말 것.

    base_dd(YYYYMMDD)를 주면 그 날짜 기준으로 조회하고(백필용), 생략하면
    오늘(KST) 기준 - 매일 자동 실행은 실행 당일 상태만 알면 되므로 충분하다.
    """
    if "ETN" in name.upper():
        return "ETN"
    if ticker in _get_etf_tickers():
        return "ETF"
    if "스팩" in name or "기업인수목적" in name:
        return "스팩"
    if re.search(r"\d*우(\([^)]*\))?[A-Z]?$", name):
        return "우선주"
    if name.endswith("리츠"):
        return "리츠"
    if base_dd is None:
        base_dd = datetime.now(KST).strftime("%Y%m%d")
    admin_issue = _get_admin_issue_tickers(base_dd)
    if name in admin_issue:
        return admin_issue[name]
    return None


# ─── 환경변수 로드 ────────────────────────────────────────────────────────────

def load_env():
    for fname in (".env.local", ".env"):
        path = os.path.join(ROOT, fname)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


# ─── 네이버 증권 상승률 상위 수집 ─────────────────────────────────────────────

def fetch_top_gainers(market: str, top_n: int = 40) -> list[dict]:
    """네이버 증권 상승률 상위 종목 수집. market: "KOSPI" 또는 "KOSDAQ".

    2026-09-12 전면 교체: 기존 PC용 sise_rise.naver 페이지가 Next.js
    SPA로 개편되면서 서버 렌더링 <table>이 아예 사라졌다(회장님이
    9/10~9/12 상승률 Top10이 하나도 안 쌓인 걸 발견해서 확인해보니,
    파싱 결과가 항상 0개였는데도 "제외 처리 후 0개"라는 경고만 찍고
    워크플로 자체는 "성공"으로 끝나 조용히 빈 데이터만 저장되고 있었다).
    네이버 모바일 앱이 쓰는 JSON API(m.stock.naver.com)로 교체 - 이 API는
    상한가(가격제한폭 도달) 종목도 이미 등락률 내림차순에 올바르게 섞여서
    주므로(item.compareToPreviousPrice.name == "UPPER_LIMIT"), 2026-08-17에
    따로 병합하던 sise_upper.naver 호출이 더 이상 필요 없어졌다."""
    stocks = []
    page, page_size = 1, 100
    try:
        while len(stocks) < top_n:
            r = requests.get(
                f"https://m.stock.naver.com/api/stocks/up/{market}",
                params={"page": page, "pageSize": page_size},
                headers=HEADERS, timeout=15,
            )
            r.raise_for_status()
            items = r.json().get("stocks", [])
            if not items:
                break
            for item in items:
                ticker = item.get("itemCode", "")
                # 2026-12-29: 코스닥 신규상장 등은 KRX가 숫자+영문 혼합 코드를
                # 줄 때가 있다(예: 0158J0 "제논"). isdigit()을 요구하면 이런
                # 정상 보통주가 통째로 빠진다 - 길이만 확인한다(ETF/우선주/
                # 스팩/리츠 등은 classify_excluded가 이름 기준으로 따로 거른다).
                if len(ticker) != 6:
                    continue
                try:
                    close = int(item["closePriceRaw"])
                    change_pct = float(item["fluctuationsRatio"])
                    volume = int(item["accumulatedTradingVolumeRaw"])
                    trade_amount = int(item.get("accumulatedTradingValueRaw") or close * volume)
                except (KeyError, ValueError):
                    continue
                stocks.append({
                    "ticker": ticker,
                    "name": item.get("stockName", ""),
                    "close": close,
                    "changePct": change_pct,
                    "volume": volume,
                    "tradeAmount": trade_amount,
                })
                if len(stocks) >= top_n:
                    break
            if len(items) < page_size:
                break
            page += 1
    except Exception as e:
        print(f"  [수집 오류] {market}: {e}")

    if not stocks:
        stocks = fetch_kiwoom_fallback_gainers(market, top_n)
    if not stocks:
        print(f"  [대체소스] 네이버 API 응답이 비어있어 KRX 정식 시세로 대체합니다: {market}")
        stocks = fetch_krx_day_prices(datetime.now(KST).strftime("%Y%m%d"), market, top_n=top_n)
    return stocks


def fetch_kiwoom_fallback_gainers(market: str, top_n: int) -> list[dict]:
    """2026-10-19 추가 - 네이버 실패 시 2차 플랜B. KRX Open API(3차, 아래 KRX 대체소스)는
    "최신 며칠치가 아직 안 올라와 있을 때가 있다"는 한계가 이미 확인돼 있어(2026-09-29
    주석 참고) 당일 대체로는 못 미덥다. 키움 REST API는 네이버처럼 실시간이라 그 자리를
    메울 수 있다(scripts/kiwoom_client.py). ⚠ 단, 키움은 토큰 발급에 사전 IP 등록이
    필요해 GitHub Actions(유동 IP)에서는 실제로 접속이 안 되는 것까지 확인됐다(회장님
    실측, 2026-10-20) - 이 함수는 로컬(고정 IP) 수동 실행에서만 효과가 있고, GH Actions
    위에서는 아래 except에 걸려 조용히 다음 단계(KRX)로 넘어간다. KIWOOM_APPKEY/
    KIWOOM_SECRET이 없거나 키움 쪽도 실패하면 빈 리스트를 반환해 호출부가 다음
    단계로 넘어가게 둔다."""
    try:
        import kiwoom_client
        stocks = kiwoom_client.fetch_top_gainers(market, top_n)
        if stocks:
            print(f"  [대체소스] 네이버 API 응답이 비어있어 키움 API(ka10027)로 대체합니다: "
                  f"{market} {len(stocks)}개 확보")
        return stocks
    except Exception as e:
        print(f"  [대체소스 실패] 키움 API {market}: {e}")
        return []


def fetch_krx_day_prices(base_dd: str, market: str, top_n: int = 40) -> list[dict]:
    """KRX 정보데이터시스템 Open API(KRX_OPENAPI_KEY)의 전종목 시세에서 등락률
    상위 top_n개를 반환한다. market: "KOSPI" 또는 "KOSDAQ".

    2026-09-29 추가 - 네이버가 올해만 세 번(08-17 상한가 누락, 09-05 URL 404,
    09-12 SPA 전면 개편) 조용히·시끄럽게 데이터를 못 주는 사고를 냈다. 지금은
    실패 시 RuntimeError로 멈추고 다음 날 사람이 백필해야 하는데, 이 함수는
    그 백필과 완전히 같은 방식(KRX 공식 전종목 시세)을 네이버 실패 그 자리에서
    자동으로 써서 그날 리포트 자체가 안 끊기게 한다. KRX_OPENAPI_KEY가 없거나
    이 API마저 실패하면 빈 리스트를 반환해 호출부가 기존처럼 실패 처리하게
    둔다(값을 지어내지 않는다). backfill_krx_historical.py의 백필 로직도
    이 함수를 그대로 재사용한다(중복 구현 방지).

    ⚠ 확인된 한계(2026-09-29): 이 엔드포인트(data-dbg.krx.co.kr, 무료/디버그
    등급으로 추정)는 최신 며칠치 데이터가 아직 안 올라와 있을 때가 있다
    (직접 확인: 9/22·9/23은 있었는데 9/24~9/28은 한동안 비어 있었음). 즉
    "오늘 당일" 대체소스로는 못 미더울 수 있어 최종 안전망이 아니라
    1차 시도로만 쓴다 - 이마저 비면 호출부가 기존처럼 실패 처리하고,
    repair_issues.py가 이후 며칠에 걸쳐 재시도한다(KRX 쪽 데이터가
    올라오면 그때 자동으로 채워짐)."""
    candidates = fetch_krx_bydd_all(base_dd, market)
    candidates.sort(key=lambda x: x["changePct"], reverse=True)
    return candidates[:top_n]


def fetch_krx_bydd_all(base_dd: str, market: str) -> list[dict]:
    """KRX Open API 전종목 시세를 정렬·제한 없이 그대로 반환하는 저수준 함수.
    market: "KOSPI" 또는 "KOSDAQ". fetch_krx_day_prices(등락률 상위)와
    fetch_krx_day_all(거래대금 계산용), backfill_krx_historical.py가 모두
    이 함수 하나로 통일해서 쓴다(2026-09-29, 이전엔 두 파일에 같은 HTTP 호출이
    복붙돼 있었다)."""
    key = os.environ.get("KRX_OPENAPI_KEY")
    if not key:
        print(f"  [대체소스 실패] KRX_OPENAPI_KEY가 없습니다 - {market} 대체 불가")
        return []
    api_market = "stk" if market == "KOSPI" else "ksq"
    try:
        r = requests.get(
            f"https://data-dbg.krx.co.kr/svc/apis/sto/{api_market}_bydd_trd",
            headers={"AUTH_KEY": key}, params={"basDd": base_dd}, timeout=30,
        )
        r.raise_for_status()
        rows = r.json().get("OutBlock_1", [])
    except Exception as e:
        print(f"  [대체소스 실패] KRX Open API {market} {base_dd}: {e}")
        return []
    if not rows:
        print(f"  [대체소스 실패] KRX Open API {market} {base_dd}: 데이터 없음(휴장일이거나 아직 미발표)")
        return []

    out = []
    for row in rows:
        try:
            # 이 엔드포인트(_bydd_trd)는 ISU_CD 필드가 이미 6자리 단축코드다
            # (종목기본정보 API의 ISU_CD와 달리 12자리 ISIN이 아님 - 2026-09-29
            # 직접 확인, 950260/인제니아로 검증됨).
            ticker = row["ISU_CD"]
            # 2026-12-29: 위 fetch_top_gainers와 같은 이유로 숫자 전용 제한을 풀었다.
            if len(ticker) != 6:
                continue
            out.append({
                "ticker": ticker,
                "name": row["ISU_NM"],
                "close": int(row["TDD_CLSPRC"]),
                "changePct": float(row["FLUC_RT"]),
                "volume": int(row["ACC_TRDVOL"]),
                "tradeAmount": int(row["ACC_TRDVAL"]),
                "priceChange": int(row.get("CMPPREVDD_PRC") or 0),
            })
        except (KeyError, ValueError):
            continue
    return out


def fetch_krx_day_all(base_dd: str) -> list[dict]:
    """KOSPI+KOSDAQ 전종목 시세를 합쳐 반환한다(거래대금 대체소스용,
    top_n 제한 없음). fetch_krx_day_prices와 같은 API를 쓰되 필터링 없이
    전량을 준다 - 거래대금 상위는 등락률이 아니라 거래대금으로 다시
    정렬해야 하므로 상위 몇 개만 잘라오면 안 된다."""
    all_stocks = []
    for market in ("KOSPI", "KOSDAQ"):
        all_stocks.extend(fetch_krx_bydd_all(base_dd, market))
    return all_stocks


def save_raw_candidates(date_str: str, kospi: list[dict], kosdaq: list[dict]):
    """평일 실행마다 그날의 원본 상승률 후보(KOSPI+KOSDAQ)를 raw_top_candidates에
    저장한다. 주간(weekly) 리포트가 실시간 재조회 대신 이 표에서 실제 일별
    등락률을 읽어 복리 계산할 수 있게 하기 위함(2026-08-01 버그 수정 - 예전엔
    '오늘' 데이터를 5번 반복 조회해 복리 계산하는 바람에 수치가 틀렸었다)."""
    now = datetime.now(KST).isoformat()
    all_rows = [
        {
            "trade_date": date_str, "market": "kospi", "ticker": s["ticker"], "name": s["name"],
            "close": s["close"], "change_pct": s["changePct"], "trade_amount": s.get("tradeAmount"),
            "updated_at": now,
        }
        for s in kospi
    ] + [
        {
            "trade_date": date_str, "market": "kosdaq", "ticker": s["ticker"], "name": s["name"],
            "close": s["close"], "change_pct": s["changePct"], "trade_amount": s.get("tradeAmount"),
            "updated_at": now,
        }
        for s in kosdaq
    ]
    # (trade_date, ticker) 중복 제거 — 같은 ticker가 KOSPI·KOSDAQ 양쪽에 존재하면
    # PostgreSQL upsert가 동일 행을 두 번 업데이트하려다 21000 오류를 낸다.
    seen: set = set()
    rows = []
    for row in all_rows:
        key = (row["trade_date"], row["ticker"])
        if key not in seen:
            seen.add(key)
            rows.append(row)
    supabase_upsert("raw_top_candidates", rows, "trade_date,ticker")


def fetch_weekly_candidates_from_db(week_start: str, week_end: str) -> dict:
    """raw_top_candidates에서 week_start~week_end 구간의 실제 일별 등락률을 모아
    ticker별 복리 누적 등락률을 계산한다(예전처럼 실시간 페이지를 반복 재조회하지
    않고, 그 주 각 평일 실행 때 실제로 저장해둔 값을 사용 - 진짜 주간 등락률)."""
    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    r = requests.get(
        f"{url}/rest/v1/raw_top_candidates?select=trade_date,ticker,name,close,change_pct"
        f"&trade_date=gte.{week_start}&trade_date=lte.{week_end}&order=trade_date.asc",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
        timeout=30,
    )
    r.raise_for_status()
    rows = r.json()

    weekly_map: dict[str, dict] = {}
    for row in rows:
        t = row["ticker"]
        if t not in weekly_map:
            weekly_map[t] = {"ticker": t, "name": row["name"], "close": row["close"], "daily_changes": []}
        weekly_map[t]["name"] = row["name"]
        weekly_map[t]["close"] = row["close"]  # 마지막(최신) 값으로 갱신
        weekly_map[t]["daily_changes"].append(row["change_pct"])
    return weekly_map


def get_daily_top10(date_str: str) -> list[dict]:
    """KOSPI+KOSDAQ 합산 상승률 상위 10종목 반환 (우선주·ETF·ETN 제외).

    수집 방식 연혁(과거 버그 기록):
    - 2026-08-17: sise_rise.naver가 상한가(+30%) 종목을 별도 sise_upper.naver로
      분리해 보여줘서 그 종목들이 통째로 빠졌던 버그 수정(sise_upper 병합 추가).
    - 2026-09-05: 전용 URL sise_rise_ksdaq.naver가 404로 없어져 KOSDAQ 종목이
      전부 빠졌던 버그 수정(?sosok=1 쿼리 파라미터로 교체).
    - 2026-09-12: sise_rise.naver 자체가 Next.js SPA로 전면 개편되며 서버
      렌더링 <table>이 사라져 위 두 수정 다 무의미해짐 - 파싱 결과가 항상
      0개인데도 "성공"으로 조용히 빈 데이터만 저장되고 있었다(회장님이
      9/10~9/12 Top10이 아예 안 쌓인 걸 발견). fetch_top_gainers를 네이버
      모바일 JSON API(m.stock.naver.com) 기반으로 전면 교체 - 이 API는
      상한가 종목도 이미 올바른 순서로 포함하므로 sise_upper 병합 자체가
      필요 없어짐(자세한 내용은 fetch_top_gainers 문서 참고)."""
    kospi = fetch_top_gainers("KOSPI", top_n=40)
    time.sleep(0.5)
    kosdaq = fetch_top_gainers("KOSDAQ", top_n=40)

    all_stocks = kospi + kosdaq
    # 등락률 내림차순 정렬, 중복 ticker 제거, 제외 대상은 건너뛰고 다음 순위로 채움
    seen = set()
    top10 = []
    for s in sorted(all_stocks, key=lambda x: x["changePct"], reverse=True):
        if s["ticker"] in seen:
            continue
        seen.add(s["ticker"])
        reason = classify_excluded(s["ticker"], s["name"], base_dd=date_str.replace("-", ""))
        if reason:
            print(f"  [제외] {s['name']} ({s['ticker']}) - {reason}")
            continue
        top10.append(s)
        if len(top10) >= 10:
            break
    if len(top10) < 10:
        print(f"  [경고] 제외 처리 후 {len(top10)}개만 확보됨 (10개 미달)")
    for i, s in enumerate(top10, 1):
        s["rank"] = i
    return top10


def get_weekly_top10(from_date: str, to_date: str) -> list[dict]:
    """
    from_date ~ to_date 기간의 주간 상승률 상위 10종목.

    2026-08-01 버그 수정: 예전엔 이 기간의 각 평일을 "다시 조회"한다면서 실제로는
    매번 네이버의 실시간(현재) 페이지만 반복 조회했다 - 그 페이지는 과거 날짜를
    보여줄 수 없는 실시간 전용 페이지라서, 결과적으로 "오늘 하루치 등락률을
    거래일 수만큼 복리 계산"하는 것과 같아져 수치가 완전히 틀렸다(예: 두산
    +271.29% = 1.30^5-1, 즉 하루 +30%를 5제곱한 값과 정확히 일치했다).
    이제는 raw_top_candidates에 매 평일 실행마다 실제로 저장해둔 그날의 원본
    후보를 읽어 진짜 일별 등락률로 복리 계산한다(save_raw_candidates 참고).
    이번 주부터 저장되므로, 과거 주(이 함수가 고쳐지기 전)는 소급 재계산이
    안 된다 - 애초에 raw_top_candidates에 그 시절 데이터가 없기 때문.
    """
    weekly_map = fetch_weekly_candidates_from_db(from_date, to_date)
    if not weekly_map:
        print(f"  [경고] raw_top_candidates에 {from_date}~{to_date} 데이터가 없습니다"
              f"(이 기간에 평일 자동 실행이 없었거나, 이 기능 도입 이전 주간입니다).")

    # 주간 누적 상승률 계산 (복리)
    for t, s in weekly_map.items():
        cumulative = 1.0
        for d in s.get("daily_changes", []):
            cumulative *= (1 + d / 100)
        s["weeklyChangePct"] = round((cumulative - 1) * 100, 2)

    candidates = sorted(weekly_map.values(), key=lambda x: x["weeklyChangePct"], reverse=True)
    top10 = []
    for s in candidates:
        reason = classify_excluded(s["ticker"], s["name"])
        if reason:
            print(f"  [제외] {s['name']} ({s['ticker']}) - {reason}")
            continue
        top10.append(s)
        if len(top10) >= 10:
            break
    if len(top10) < 10:
        print(f"  [경고] 제외 처리 후 {len(top10)}개만 확보됨 (10개 미달)")
    for i, s in enumerate(top10, 1):
        s["rank"] = i
        s["changePct"] = s["weeklyChangePct"]
    return top10


# ─── 기업개요(무슨 사업을 하는 회사인지) ──────────────────────────────────────

def fetch_company_overview(ticker: str) -> str:
    """이 회사가 무슨 사업으로 매출을 내는지(기업개요) 1~3문장을 가져온다.

    2026-09-17 추가(회장님 요청 - "상승 이유를 작성할 때 그 회사가 일단
    무엇을 하는 회사인지도 같이 붙여달라"). WISE(FnGuide)가 제공하고
    navercomp.wisereport.co.kr(과거 finance.naver.com 기업개요 탭이 iframe으로
    끌어오던 바로 그 소스)에 실리는 공식 기업개요 문구를 그대로 쓴다 - 뉴스처럼
    매일 바뀌는 내용이 아니라 회사의 사업 구조를 설명하는 정적인 정보라
    LLM에게 추측시키는 것보다 이 쪽이 훨씬 정확하다.

    ⚠ 이 페이지는 UTF-8이다(finance.naver.com 계열의 EUC-KR과 다름 - 직접
    확인 필요, 안 그러면 한글이 깨진다)."""
    try:
        r = requests.get(
            "https://navercomp.wisereport.co.kr/v2/company/c1010001.aspx",
            params={"cmp_cd": ticker}, headers=HEADERS, timeout=10,
        )
        r.encoding = "utf-8"
        soup = BeautifulSoup(r.text, "html.parser")
        ul = soup.select_one("ul.dot_cmp")
        if not ul:
            return ""
        sentences = [li.get_text(strip=True) for li in ul.select("li") if li.get_text(strip=True)]
        return " ".join(sentences)[:400]
    except Exception as e:
        print(f"    [기업개요 수집 오류] {ticker}: {e}")
        return ""


# ─── 재무 정보(기업실적분석) ──────────────────────────────────────────────────

def fetch_financials_detail(ticker: str) -> tuple[dict, str, str]:
    """가장 최근 실제 발표된 분기 실적(컨센서스/추정치 제외)을 읽어온다.
    매출증가율은 같은 분기 전년동기 대비.

    돌려주는 값: (financials, status, error)
      status='ok'    - 값을 찾음(financials가 채워짐)
      status='empty' - 조회는 됐지만 값이 없음. 공시를 안 했거나(예: 아리바이오랩
                       261780 - 최근 분기 매출액 칸이 전부 "-") 네이버에 아직 실제
                       발표 실적이 안 올라온 경우다. 일시적 장애가 아니라 그 종목에
                       값이 원래 없는 상태이므로, 호출부는 장애로 다루지 않는다.
      status='error' - 네트워크·API 오류·응답 형식 이상 등 실제 장애(error에 메시지).

    2026-12-06 분리: 예전에는 모든 예외를 삼키고 {}만 돌려줘서 "공시 없음"과
    "네이버 API 장애"를 구분할 수 없었다(자동 이슈 수리에서 공시를 안 한 종목이
    매일 경고(alert_only)로 남던 원인 - 회장님 지시로 값이 없으면 넘어가게 수정).
    값만 필요한 기존 호출부는 아래 fetch_financials()를 그대로 쓰면 된다.

    2026-09-17 교체: 기존 소스이던 finance.naver.com/item/main.naver의
    "기업실적분석" 표가 이 세션에서 반복된 것과 같은 Next.js SPA 개편으로
    서버 렌더링 <table>이 사라져(tables 0개) 9/10부터 모든 종목의 재무정보가
    조용히 {}(누락)로 저장되고 있었다(회장님 발견 - "9/10부터 재무정보가
    누락되기 시작했다"). m.stock.naver.com/api/stock/{ticker}/finance/quarter
    JSON API로 교체 - trTitleList의 isConsensus="Y"가 예전 "(E)" 추정치
    표기와 같은 역할을 한다."""
    try:
        r = requests.get(
            f"https://m.stock.naver.com/api/stock/{ticker}/finance/quarter",
            headers=HEADERS, timeout=10,
        )
        if r.status_code == 404:  # 상장폐지·미등록 등 - 조회는 됐지만 값이 없는 상태
            return {}, "empty", ""
        r.raise_for_status()
        info = r.json().get("financeInfo") or {}
        periods = info.get("trTitleList") or []
        row_list = info.get("rowList") or []
        rows = {row["title"]: row.get("columns", {}) for row in row_list}
        if not periods or not rows:
            return {}, "empty", ""

        def num(label, key):
            cell = rows.get(label, {}).get(key)
            if not cell or not cell.get("value"):
                return None
            try:
                return float(cell["value"].replace(",", ""))
            except ValueError:
                return None

        # 뒤(최신)에서부터 훑어 컨센서스(추정치)가 아닌 첫 분기 = 가장 최근 실제 발표 분기.
        idx = None
        for i in range(len(periods) - 1, -1, -1):
            if periods[i].get("isConsensus") != "Y":
                idx = i
                break
        if idx is None:
            return {}, "empty", ""

        key = periods[idx]["key"]
        revenue = num("매출액", key)
        operating_profit = num("영업이익", key)
        operating_margin = num("영업이익률", key)
        if revenue is None or operating_profit is None:
            # 공시를 안 했거나 네이버에 아직 실적이 안 올라온 경우(예: 아리바이오랩).
            return {}, "empty", ""

        # 전년동기(4분기 전) 매출액으로 YoY 매출증가율 계산
        revenue_growth = None
        prev_idx = idx - 4
        if prev_idx >= 0:
            prev_revenue = num("매출액", periods[prev_idx]["key"])
            if prev_revenue:
                revenue_growth = round((revenue - prev_revenue) / prev_revenue * 100, 1)

        y, m = key[:4], key[4:6]
        q = {"03": 1, "06": 2, "09": 3, "12": 4}.get(m, 0)
        period = f"{y}년 {q}분기" if q else periods[idx].get("title", key)

        return {
            "period": period,
            "revenue": int(revenue * 1e8),           # 억원 -> 원
            "operatingProfit": int(operating_profit * 1e8),
            "operatingMargin": operating_margin,
            "revenueGrowth": revenue_growth,
        }, "ok", ""
    except Exception as e:
        print(f"    [재무정보 수집 오류] {ticker}: {e}")
        return {}, "error", str(e)


def fetch_financials(ticker: str) -> dict:
    """재무정보 값만 필요한 기존 호출부용 래퍼. 값이 없거나 오류면 {}. """
    return fetch_financials_detail(ticker)[0]


# ─── OHLCV + 기술적 지표 ─────────────────────────────────────────────────────

def fetch_ohlcv(ticker: str, count: int = 120) -> list[dict]:
    """네이버 fchart API에서 OHLCV 데이터 수집."""
    url = (
        f"https://fchart.stock.naver.com/sise.nhn"
        f"?symbol={ticker}&timeframe=day&count={count}&requestType=0"
    )
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        # EUC-KR XML → UTF-8 변환 후 파싱
        xml_text = r.content.decode("euc-kr", errors="replace")
        xml_text = xml_text.replace('encoding="EUC-KR"', 'encoding="UTF-8"')
        root = ElementTree.fromstring(xml_text.encode("utf-8"))
        ohlcv = []
        for item in root.findall(".//item"):
            parts = item.get("data", "").split("|")
            if len(parts) < 6:
                continue
            date_raw, open_, high, low, close_, vol = parts[:6]
            try:
                ohlcv.append({
                    "date": f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:]}",
                    "open": int(open_),
                    "high": int(high),
                    "low": int(low),
                    "close": int(close_),
                    "volume": int(vol),
                })
            except Exception:
                continue
        return ohlcv
    except Exception as e:
        print(f"  [OHLCV 오류] {ticker}: {e}")
        return []


def calc_ma(closes: list[float], period: int) -> float | None:
    if len(closes) < period:
        return None
    return round(sum(closes[-period:]) / period, 0)


def calc_ma_lines(ohlcv_full: list[dict], window: int = 60) -> dict:
    """차트에 그릴 이동평균선 '시계열'을 계산한다(2026-08-08, 회장님 요청 -
    "차트 그림에 5/20/60/120일선을 같이 넣어줄 수 있어?"). calc_technicals의
    ma5/ma20/ma60/ma120은 최신 시점 값 1개뿐이라 선을 그릴 수 없어서 별도로
    분리 - 화면에 보여줄 최근 `window`일 각각에 대해 그 시점 기준 이동평균을
    구한다. ma120은 화면 첫 날짜 기준으로도 120일 이전 데이터가 있어야 끊기지
    않으므로, 호출하는 쪽에서 ohlcv_full을 window+120일 이상 넉넉히 넘겨야 한다
    (신규상장 등으로 데이터가 부족하면 해당 구간은 null로 남는다 - 값을
    지어내지 않음)."""
    closes = [c["close"] for c in ohlcv_full]
    n = len(closes)
    start = max(0, n - window)
    result = {"ma5": [], "ma20": [], "ma60": [], "ma120": []}
    for i in range(start, n):
        window_closes = closes[: i + 1]
        result["ma5"].append(calc_ma(window_closes, 5))
        result["ma20"].append(calc_ma(window_closes, 20))
        result["ma60"].append(calc_ma(window_closes, 60))
        result["ma120"].append(calc_ma(window_closes, 120))
    return result


def calc_disparity(close: int, ma20: float | None) -> float | None:
    """이격도: 현재가가 20일 이동평균선 대비 몇 % 위/아래에 있는지(2026-08-08
    추세 판정 강화 - 정배열/역배열은 방향만 알려주고 '단기 과열/과매도'는
    안 알려줘서 보조 지표로 추가). +20% 이상이면 단기 과열, -20% 이하면
    단기 과매도 구간으로 흔히 해석한다(정식 매매 신호가 아니라 참고용)."""
    if not ma20:
        return None
    return round((close - ma20) / ma20 * 100, 1)


def calc_adx(highs: list[float], lows: list[float], closes: list[float],
             period: int = 14) -> float | None:
    """ADX(Average Directional Index, Wilder 방식): 추세의 '강도'를 0~100으로
    나타낸다(방향은 안 알려줌 - calc_trend의 방향 판정과 상호보완).
    통상 25 이상이면 뚜렷한 추세, 20 미만이면 추세 약함(횡보)으로 해석한다.
    14일 Wilder 평활을 쓰므로 최소 2*period+1개 이상의 일봉이 있어야
    계산되고, 부족하면 None을 반환한다(백필 초기·신규상장 종목 등)."""
    n = len(closes)
    if n < period * 2 + 1:
        return None

    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, n):
        high, low, prev_close = highs[i], lows[i], closes[i - 1]
        prev_high, prev_low = highs[i - 1], lows[i - 1]
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        up_move = high - prev_high
        down_move = prev_low - low
        plus_dm.append(up_move if up_move > down_move and up_move > 0 else 0)
        minus_dm.append(down_move if down_move > up_move and down_move > 0 else 0)
        trs.append(tr)

    def wilder_smooth(values: list[float]) -> list[float]:
        smoothed = [sum(values[:period])]
        for v in values[period:]:
            smoothed.append(smoothed[-1] - smoothed[-1] / period + v)
        return smoothed

    tr_s = wilder_smooth(trs)
    plus_dm_s = wilder_smooth(plus_dm)
    minus_dm_s = wilder_smooth(minus_dm)

    dx_list = []
    for tr_v, pdm_v, mdm_v in zip(tr_s, plus_dm_s, minus_dm_s):
        if tr_v == 0:
            continue
        plus_di = 100 * pdm_v / tr_v
        minus_di = 100 * mdm_v / tr_v
        di_sum = plus_di + minus_di
        if di_sum == 0:
            continue
        dx_list.append(100 * abs(plus_di - minus_di) / di_sum)

    if len(dx_list) < period:
        return None
    return round(sum(dx_list[-period:]) / period, 1)


def calc_trend(ma5: float | None, ma20: float | None, ma60: float | None,
                ma120: float | None) -> str:
    """정배열/역배열 기반 3단계 추세 판정(2026-08-08, 회장님 요청으로 ma5 vs
    ma20 단순 비교에서 강화). 단기(5)>중기(20)>중장기(60)>장기(120) 이동평균이
    전부 순서대로 나열되면 "상승추세", 전부 역순이면 "하락추세", 그 외 섞여
    있으면 "횡보"로 판정한다. ma60/ma120은 상장 초기 종목·백필 기간 제한으로
    None일 수 있어, 그 경우 확보된 이동평균선만으로 같은 방식(정배열/역배열/
    횡보)을 판정한다(최소 ma5, ma20은 있어야 하고, 그마저 없으면 "횡보")."""
    mas = [m for m in (ma5, ma20, ma60, ma120) if m is not None]
    if len(mas) < 2:
        return "횡보"
    if all(mas[i] > mas[i + 1] for i in range(len(mas) - 1)):
        return "상승추세"
    if all(mas[i] < mas[i + 1] for i in range(len(mas) - 1)):
        return "하락추세"
    return "횡보"


def calc_w52(ohlcv_long: list[dict], date_str: str) -> tuple[int, int] | None:
    """date_str 기준 직전 365일(달력) 고가/저가. 2026-09-26 신설(회장님 지적 - "52주
    고가/저가 조회가 안 된다", 전수조사로 확인): 예전엔 일봉 200개(약 9.5개월)의
    high/low 극값을 "52주"로 썼고, 거래정지·데이터 결측일의 high/low=0이 그대로
    섞여 52주 저가가 0으로 저장된 행이 다수였다. 고가/저가가 0인 일봉은 종가로
    대체한다(값을 지어내지 않고 실제 관측된 종가만 사용). 구간에 데이터가 없으면
    None(호출부가 기존 값을 유지)."""
    lim = (datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
    win = [x for x in ohlcv_long if lim < x["date"] <= date_str and x["close"] > 0]
    if not win:
        return None
    hi = max(x["high"] if x["high"] > 0 else x["close"] for x in win)
    lo = min(x["low"] if x["low"] > 0 else x["close"] for x in win)
    return hi, lo


def calc_technicals(ohlcv: list[dict], close: int, volume: int,
                    ohlcv_52w: list[dict] | None = None, date_str: str | None = None) -> dict:
    closes = [c["close"] for c in ohlcv]
    volumes = [c["volume"] for c in ohlcv]
    highs = [c["high"] for c in ohlcv]
    lows = [c["low"] for c in ohlcv]

    ma5 = calc_ma(closes, 5)
    ma20 = calc_ma(closes, 20)
    ma60 = calc_ma(closes, 60)
    ma120 = calc_ma(closes, 120)

    w52 = calc_w52(ohlcv_52w, date_str) if (ohlcv_52w and date_str) else None
    if w52:
        w52_high, w52_low = w52
    else:
        pos_h = [h for h in highs[-252:] if h > 0]
        pos_l = [l for l in lows[-252:] if l > 0]
        w52_high = max(pos_h) if pos_h else close
        w52_low = min(pos_l) if pos_l else close

    vol_avg20 = int(sum(volumes[-20:]) / min(20, len(volumes))) if volumes else 0
    vol_ratio = round(volume / vol_avg20, 1) if vol_avg20 else 0

    pct_from_high = round((close - w52_high) / w52_high * 100, 1) if w52_high else 0
    pct_from_low = round((close - w52_low) / w52_low * 100, 1) if w52_low else 0

    trend = calc_trend(ma5, ma20, ma60, ma120)
    disparity = calc_disparity(close, ma20)
    adx = calc_adx(highs, lows, closes)

    # 골든크로스/데드크로스 감지 (최근 3일)
    cross = None
    if len(closes) >= 22:
        prev_ma5 = calc_ma(closes[:-1], 5)
        prev_ma20 = calc_ma(closes[:-1], 20)
        if prev_ma5 and prev_ma20 and ma5 and ma20:
            if prev_ma5 <= prev_ma20 and ma5 > ma20:
                cross = "골든크로스"
            elif prev_ma5 >= prev_ma20 and ma5 < ma20:
                cross = "데드크로스"

    return {
        "ma5": ma5,
        "ma20": ma20,
        "ma60": ma60,
        "ma120": ma120,
        "current": close,
        "w52High": w52_high,
        "w52Low": w52_low,
        "pctFromHigh": pct_from_high,
        "pctFromLow": pct_from_low,
        "volToday": volume,
        "volAvg20": vol_avg20,
        "volRatio": vol_ratio,
        "trend": trend,
        "disparity": disparity,
        "adx": adx,
        "cross": cross,
    }


# ─── 네이버 뉴스 수집 ─────────────────────────────────────────────────────────

def fetch_article_summary(url: str) -> str:
    try:
        if "n.news.naver.com" in url:
            # 통합검색(fetch_naver_general_news)에서 오는 링크는 이미 실제 기사
            # 주소라 리다이렉트가 없고, 이 페이지는 UTF-8이다 - euc-kr을 강제하면 깨진다.
            r = requests.get(url, headers=HEADERS, timeout=8)
            r.encoding = r.apparent_encoding or "utf-8"
        else:
            r = requests.get(url, headers=HEADERS, timeout=8)
            r.encoding = "euc-kr"
            # finance.naver.com/item/news_read.naver는 실제 기사를 주지 않고
            # <SCRIPT>top.location.href='https://n.news.naver.com/...'</SCRIPT> 로만 응답한다.
            # requests는 이 JS 리다이렉트를 따라가지 않으므로 직접 파싱해서 재요청한다.
            m = re.search(r"top\.location\.href=['\"]([^'\"]+)['\"]", r.text)
            if m:
                r = requests.get(m.group(1), headers=HEADERS, timeout=8)
                r.encoding = r.apparent_encoding or "utf-8"
        soup = BeautifulSoup(r.text, "html.parser")
        content = soup.select_one("#dic_area, #newsct_article, .newsct_article, #articeBody, .article_body, #content")
        text = content.get_text(" ", strip=True) if content else soup.get_text(" ", strip=True)
        return re.sub(r"\s+", " ", text)[:400]
    except Exception:
        return ""


def fetch_stock_news(ticker: str, target_date: str, max_articles: int = 15,
                     days_before: int = 5, days_after: int = 5) -> list[dict]:
    """target_date 기준 days_before일 전 ~ days_after일 후 사이의 종목 뉴스를 수집한다.
    기본은 대칭 ±5일(기존 동작 유지). 뉴스가 아예 안 잡히는 종목을 뒤늦게 다시
    확인할 때는 days_after=0, days_before=7처럼 "그날부터 앞선 1주일"만 보도록
    호출한다(2026-08-06, 회장님 요청 - patch_gainer_fields.py --mode news 참고).

    2026-09-17 교체: 기존 소스이던 finance.naver.com/item/news_news.nhn이
    네이버 쪽에서 완전히 종료됐다(HTTP 410 Gone, 응답 본문에 "Npay 종목뉴스
    서비스가 자동으로 종료되었습니다"라고 명시돼 있음 - 이 세션에서 반복된
    "네이버가 예전 페이지를 신버전으로 교체하며 조용히 깨뜨리는" 패턴과 같은
    종류지만, 이번엔 아예 서비스 자체가 없어진 경우다). 상승률 10위 종목의
    40%가 뉴스 0건으로 저장되는 걸 회장님이 지적해서 발견했다.
    m.stock.naver.com/api/news/stock/{ticker} JSON API로 교체 - 기사 본문
    요약(body)까지 이미 포함돼 있어 이전처럼 각 기사를 다시 열어
    fetch_article_summary()로 파싱할 필요도 없어졌다."""
    articles = []
    target = datetime.strptime(target_date, "%Y-%m-%d").date()
    lower_bound = target - timedelta(days=days_before)
    upper_bound = target + timedelta(days=days_after)

    for page in range(1, 6):
        try:
            r = requests.get(
                f"https://m.stock.naver.com/api/news/stock/{ticker}",
                params={"page": page, "pageSize": 20},
                headers=HEADERS, timeout=10,
            )
            r.raise_for_status()
            groups = r.json()
        except Exception:
            break
        if not groups:
            break

        found_in_range = False
        reached_lower_bound = False
        for group in groups:
            item = (group.get("items") or [None])[0]
            if not item:
                continue
            try:
                art_date = datetime.strptime(item["datetime"][:8], "%Y%m%d").date()
            except (KeyError, ValueError):
                continue

            if art_date < lower_bound:
                reached_lower_bound = True
                break
            if art_date > upper_bound:
                continue

            found_in_range = True
            news_url = item.get("mobileNewsUrl") or ""
            title = item.get("titleFull") or item.get("title") or ""
            summary = re.sub(r"\s+", " ", item.get("body", "")).strip()
            articles.append({"title": title, "summary": summary, "date": str(art_date), "url": news_url})

            if len(articles) >= max_articles:
                return articles

        if reached_lower_bound or not found_in_range:
            break
        time.sleep(0.3)

    return articles


def relative_label(article_date: str, target_date: str) -> str:
    """기사 날짜가 리포트 날짜(target_date) 기준으로 며칠/몇 주/몇 개월 전인지
    표시용 문구를 만든다(2026-08-08 회장님 요청 - "당일 기사가 아니면 옆에
    며칠 전/몇 주 전인지 표기"). 기사가 리포트 날짜보다 미래거나 당일이면
    "당일"로 취급한다."""
    a = datetime.strptime(article_date, "%Y-%m-%d").date()
    t = datetime.strptime(target_date, "%Y-%m-%d").date()
    diff = (t - a).days
    if diff <= 0:
        return "당일"
    if diff < 7:
        return f"{diff}일 전"
    if diff < 30:
        return f"{diff // 7}주 전"
    return f"{diff // 30}개월 전"


def fetch_naver_general_news(query: str, target_date: str, max_articles: int = 15,
                             days_before: int = 30, days_after: int = 0) -> list[dict]:
    """네이버 금융 종목뉴스 탭(fetch_stock_news)에서 못 찾을 때 쓰는 2차 소스 -
    네이버 통합 뉴스검색(모바일, m.search.naver.com). 2026-08-08 추가(회장님
    요청 - 크롤링 범위 확대). 종목코드가 아니라 종목명으로 검색하므로 동명
    기업 기사가 섞일 위험이 있어 반드시 종목뉴스 탭이 비었을 때만 보조로 쓴다.

    ⚠ 개별 기사의 정확한 게시일을 이 검색 결과 화면에서 안정적으로 뽑을
    방법을 찾지 못했다(모바일 검색도 날짜가 DOM에 노출되지 않음) - 없는
    사실을 지어내지 않기 위해 기사별 date는 채우지 않고, 호출 쪽에서
    "검색에 사용한 범위"(예: 1개월 이내)만 표시하게 한다."""
    target = datetime.strptime(target_date, "%Y-%m-%d").date()
    date_from = (target - timedelta(days=days_before)).strftime("%Y.%m.%d")
    date_to = (target + timedelta(days=days_after)).strftime("%Y.%m.%d")
    articles = []
    try:
        r = requests.get(
            "https://m.search.naver.com/search.naver",
            params={
                "where": "m_news", "query": query, "sort": "1",
                "ds": date_from, "de": date_to,
                "nso": f"so:r,p:from{date_from.replace('.', '')}to{date_to.replace('.', '')}",
            },
            headers=HEADERS, timeout=15,
        )
        soup = BeautifulSoup(r.text, "html.parser")
        seen = set()
        for a in soup.select('a[href*="n.news.naver.com"], a[href*="news.naver.com"]'):
            href = a.get("href", "")
            title = a.get_text(strip=True)
            if not href or not title or href in seen:
                continue
            seen.add(href)
            summary = fetch_article_summary(href)
            articles.append({"title": title, "summary": summary, "url": href, "date": None})
            if len(articles) >= max_articles:
                break
    except Exception as e:
        print(f"    [네이버 통합검색 오류] {query}: {e}")
    return articles


def fetch_stock_news_staged(ticker: str, name: str, target_date: str,
                            max_articles: int = 15) -> tuple[list[dict], str]:
    """당일 → 과거 1주일 → 과거 2주일 → 과거 1개월 순으로 범위를 넓혀가며 뉴스를
    찾는다(2026-08-08 회장님 요청). 각 단계에서 기사를 찾으면 그 단계에서 멈춘다.
    네이버 종목뉴스 탭에서 1개월까지도 못 찾으면, 2차 소스(네이버 통합
    뉴스검색, 종목명으로 검색)를 같은 4단계로 한 번 더 시도한다.
    반환값의 두 번째 항목은 실제로 기사를 찾은 단계 이름(로그·검증용) -
    "(통합검색)" 접미사가 붙으면 2차 소스에서 찾은 것."""
    stages = [("당일", 0), ("1주일", 7), ("2주일", 14), ("1개월", 30)]
    for stage_name, days_before in stages:
        articles = fetch_stock_news(ticker, target_date, max_articles=max_articles,
                                    days_before=days_before, days_after=0)
        if articles:
            return articles, stage_name
    for stage_name, days_before in stages:
        if days_before == 0:
            continue  # 통합검색은 "당일"만 걸면 결과가 거의 없어 의미가 적어 건너뜀
        articles = fetch_naver_general_news(name, target_date, max_articles=max_articles,
                                            days_before=days_before, days_after=0)
        if articles:
            return articles, f"{stage_name}(통합검색)"
    return [], "없음"


def news_to_dicts(articles: list[dict], target_date: str, limit: int = 5,
                  stage: str | None = None) -> list[dict]:
    """기사 리스트를 저장용 {title, summary, url, date, relativeLabel} 형태로 변환한다.
    이전에는 date를 저장하지 않아 사이트에서 "며칠 전"을 계산할 방법이 없었다.

    stage에 "(통합검색)"이 붙어 있으면(2차 소스, fetch_naver_general_news) 그
    기사들은 정확한 날짜를 모른다(date=None) - "3일 전"처럼 지어내지 않고,
    검색에 실제로 쓴 범위를 그대로 라벨로 쓴다(예: "1개월 이내")."""
    approx_label = f"{stage.replace('(통합검색)', '')} 이내" if stage and "통합검색" in stage else None
    out = []
    for a in articles[:limit]:
        date = a.get("date")
        if date:
            label = relative_label(date, target_date)
        else:
            date = None
            label = approx_label or "날짜 확인 안 됨"
        out.append({
            "title": a["title"], "summary": a["summary"], "url": a["url"],
            "date": date, "relativeLabel": label,
        })
    return out


# ─── Groq 분석 (Llama 3.3 70B, 무료 API) ───────────────────────────────────────

class GroqQuotaExhausted(Exception):
    """Groq 429가 재시도 후에도 풀리지 않을 때 발생시켜 전체 실행을 중단시킨다."""


_KANA_RE = re.compile(r"[぀-ヿ]")  # 히라가나/가타카나 - 한국어에는 없음
# 2026-08-12 확장: 일본어만 걸러내다 보니 태국어(สำค)·베트남어(tương)·
# 중국어 한자(反应) 같은 다른 언어 혼입은 못 잡고 있었다(회장님이 옵시디언
# 볼트로 옮기다가 발견 - daily_gainers 310행 중 205행에서 발견). 한국어
# 텍스트에 나올 일이 없는 문자 범위를 최대한 넓게 잡는다. 다만 "masih",
# "hareket"처럼 영문자만으로 이뤄진 인도네시아어/터키어 단어는 문자 범위로는
# 구분이 안 돼 이 검사로 못 잡는다(알려진 한계).
_FOREIGN_SCRIPT_RE = re.compile(
    r"[぀-ヿ"          # 일본어 히라가나/가타카나
    r"฀-๿"    # 태국어
    r"一-鿿"    # 중국어/한자(한국어 실사용 텍스트엔 거의 안 나옴)
    r"ƀ-ɏ"    # 라틴 확장(베트남어 ư/ơ 등)
    r"Ḁ-ỿ"    # 라틴 확장 추가(베트남어 성조 결합문자 등)
    r"]"
)


def has_language_issue(text: str) -> bool:
    """Groq(llama-3.3-70b)/Gemini가 "반드시 순수 한국어로만 작성" 지시를
    가끔 무시하고 다른 언어로 응답하는 사례가 실제로 여러 건 확인됐다
    (2026-08-04/05 일본어, 2026-08-12 태국어/베트남어/중국어 한자 - 회장님
    지적). 한국어에 나올 일 없는 문자 범위 존재를 언어 오염의 신호로 쓴다."""
    return bool(_FOREIGN_SCRIPT_RE.search(text))


def _call_groq_model(client, model: str, prompt: str, max_retries: int) -> str | None:
    """model 하나로 재시도까지 시도한다. 재시도 소진 후에도 안 풀리면 None
    (호출부가 다음 모델로 넘어가거나 최종 실패 처리하게)."""
    wait = 60
    last_text = ""
    for attempt in range(max_retries):
        try:
            resp = client.chat.completions.create(
                model=model,
                max_tokens=3000,
                messages=[{"role": "user", "content": prompt}],
            )
            text = resp.choices[0].message.content or ""
            if has_language_issue(text):
                last_text = text
                print(f"    [Groq 언어 오염] {model} 일본어 감지, 재시도 ({attempt+1}/{max_retries})...")
                continue
            return text
        except RateLimitError as e:
            retry_after = None
            try:
                retry_after = e.response.headers.get("retry-after")
            except Exception:
                pass
            wait_sec = min(int(float(retry_after)) + 5, 120) if retry_after else wait
            print(f"    [Groq 429] {model} {wait_sec}초 대기 후 재시도 ({attempt+1}/{max_retries})...")
            time.sleep(wait_sec)
            wait = min(wait * 2, 120)
        except APIStatusError as e:
            print(f"    [Groq 오류] {model}: {e}")
            return ""
    if last_text:
        # 언어 오염이 재시도로도 안 풀림 - 할당량 문제가 아니므로 중단시키지 않고
        # 마지막 응답을 그대로 반환한다(사후 검사로 다시 잡아낼 수 있음).
        print(f"    [Groq 언어 오염] {model} 재시도 소진 - 마지막 응답을 그대로 사용")
        return last_text
    return None


def call_groq_with_retry(client, prompt: str, max_retries: int = 4) -> str:
    """기본 모델(GROQ_MODEL)로 시도하고, 재시도까지 다 소진하면(대개 무료 티어
    일일 토큰 한도 소진) GROQ_FALLBACK_MODELS를 순서대로 한 번씩 더 시도한다
    (2026-09-29 추가 - 8/30 백필 중 120b 모델 TPD를 다 써서 전체가 멈췄던 걸
    사람이 20b로 수동 전환해 마무리한 적이 있어, 그 과정을 자동화했다). 모든
    모델이 다 실패해야만 GroqQuotaExhausted를 던진다."""
    for model in [GROQ_MODEL] + GROQ_FALLBACK_MODELS:
        text = _call_groq_model(client, model, prompt, max_retries)
        if text is not None:
            if model != GROQ_MODEL:
                print(f"    [Groq 대체모델] {GROQ_MODEL} 소진 - {model}로 계속 진행")
            return text
    raise GroqQuotaExhausted(
        f"Groq 429(rate_limit_error)가 기본 모델과 대체 모델({', '.join(GROQ_FALLBACK_MODELS)}) "
        f"모두에서 {max_retries}회 재시도 후에도 풀리지 않았습니다. 무료 할당량이 소진된 것으로 "
        "보여 자동 실행을 중단합니다. 할당량 회복 후 사람이 직접(workflow_dispatch 등으로) "
        "다시 실행해야 합니다."
    )


def build_analysis_prompt(name: str, ticker: str, date_str: str, change_pct: float,
                          articles: list[dict], technicals: dict | None = None,
                          is_weekly: bool = False) -> str:
    """Groq/Gemini 등 어떤 LLM을 쓰든 동일한 프롬프트를 쓰기 위해 분리(백필
    스크립트가 별도 할당량의 Gemini로 이 함수를 재사용함 - analyze_stock 참고)."""
    period = "주간" if is_weekly else "당일"
    arts_text = "\n".join(
        f"[기사 {i}] ({a.get('date', date_str)}) {a['title']}\n{a['summary']}"
        for i, a in enumerate(articles, 1)
    )

    t = technicals or {}
    technicals_section = (
        f"ma5={t.get('ma5')}, ma20={t.get('ma20')}, ma60={t.get('ma60')}, ma120={t.get('ma120')}, "
        f"현재가={t.get('current')}, 52주고가={t.get('w52High')}, 52주저가={t.get('w52Low')}, "
        f"고가대비={t.get('pctFromHigh')}%, 저가대비={t.get('pctFromLow')}%, "
        f"거래량비율(20일평균 대비)={t.get('volRatio')}, 추세(정배열/역배열 기준)={t.get('trend')}, "
        f"이격도(20일선 대비)={t.get('disparity')}%, ADX(추세강도, 25 이상이면 뚜렷한 추세, "
        f"20 미만이면 추세 약함)={t.get('adx')}, "
        f"골든/데드크로스 발생 여부={t.get('cross') or '크로스 없음'}"
    )

    return f"""당신은 한국 주식 전문 애널리스트입니다.
아래 종목의 {period} 급등 이유와 차트 분석을 실제 수집된 기사를 바탕으로 작성하세요.
반드시 순수 한국어로만 작성하세요. "附近", "以上", "現在"처럼 한자를 섞어 쓰지 말고,
"부근", "이상", "현재"처럼 한글로만 표기하세요.

종목: {name} ({ticker})
날짜: {date_str}
{period} 상승률: +{change_pct:.2f}%

=== 실제 수집 기사 {len(articles)}개 ===
{arts_text}

=== 실제 계산된 기술적 지표 (차트 분석은 반드시 이 수치만 근거로 작성) ===
{technicals_section}

아래 형식으로 작성하세요:

[riseReason]
기사에서 확인된 핵심 급등 원인을 3~5문장으로 서술하세요.
- 계약금액·수주액·수익률 등 구체적 수치가 있으면 반드시 포함
- 추측이 아닌 기사에서 확인된 사실만 작성
- 위 기사에 없는 사건(공시 종류, 계약 상대방, 날짜, 금액 등)은 절대 지어내지 마세요
- 200자 이상

[chartAnalysis]
위 "실제 계산된 기술적 지표"에 있는 수치만 근거로 이동평균선 배열, 거래량 특이점,
지지·저항 구간 등 기술적 특징과 향후 주목할 가격대 또는 리스크 요인을 150자 이상으로
작성하세요. "골든/데드크로스 발생 여부"가 "크로스 없음"이면 골든크로스나 데드크로스가
발생했다고 쓰지 마세요.
"""


def build_chart_only_prompt(name: str, ticker: str, date_str: str, change_pct: float,
                            technicals: dict | None = None, is_weekly: bool = False) -> str:
    """뉴스 기사가 전혀 없어 riseReason은 못 채우더라도, 차트 분석은 기술적
    지표만으로 작성 가능하다(2026-08-07 - 회장님이 뉴스 없는 종목의 차트
    해설 누락을 지적해 추가). build_analysis_prompt의 [chartAnalysis] 부분만
    떼어낸 버전."""
    period = "주간" if is_weekly else "당일"
    t = technicals or {}
    technicals_section = (
        f"ma5={t.get('ma5')}, ma20={t.get('ma20')}, ma60={t.get('ma60')}, ma120={t.get('ma120')}, "
        f"현재가={t.get('current')}, 52주고가={t.get('w52High')}, 52주저가={t.get('w52Low')}, "
        f"고가대비={t.get('pctFromHigh')}%, 저가대비={t.get('pctFromLow')}%, "
        f"거래량비율(20일평균 대비)={t.get('volRatio')}, 추세(정배열/역배열 기준)={t.get('trend')}, "
        f"이격도(20일선 대비)={t.get('disparity')}%, ADX(추세강도, 25 이상이면 뚜렷한 추세, "
        f"20 미만이면 추세 약함)={t.get('adx')}, "
        f"골든/데드크로스 발생 여부={t.get('cross') or '크로스 없음'}"
    )
    return f"""당신은 한국 주식 전문 애널리스트입니다.
아래 종목의 {period} 차트를 실제 계산된 기술적 지표만 근거로 분석하세요.
반드시 순수 한국어로만 작성하세요. 한자나 다른 언어를 섞지 마세요.

종목: {name} ({ticker})
날짜: {date_str}
{period} 상승률: +{change_pct:.2f}%

=== 실제 계산된 기술적 지표 (반드시 이 수치만 근거로 작성) ===
{technicals_section}

[chartAnalysis]
위 수치만 근거로 이동평균선 배열, 거래량 특이점, 지지·저항 구간 등 기술적
특징과 향후 주목할 가격대 또는 리스크 요인을 150자 이상으로 작성하세요.
"골든/데드크로스 발생 여부"가 "크로스 없음"이면 골든크로스나 데드크로스가
발생했다고 쓰지 마세요. 뉴스나 상승 이유는 언급하지 말고 차트/지표
얘기만 하세요.
"""


def parse_analysis_response(text: str) -> tuple[str, str]:
    rise, chart = "", ""
    m_rise = re.search(r"\[riseReason\](.*?)(?=\[chartAnalysis\]|$)", text, re.DOTALL)
    m_chart = re.search(r"\[chartAnalysis\](.*?)$", text, re.DOTALL)
    if m_rise:
        rise = m_rise.group(1).strip()
    if m_chart:
        chart = m_chart.group(1).strip()
    return rise, chart


def parse_chart_only_response(text: str) -> str:
    m = re.search(r"\[chartAnalysis\](.*?)$", text, re.DOTALL)
    return m.group(1).strip() if m else text.strip()


def fetch_industry_peers(ticker: str, max_peers: int = 2) -> list[str]:
    """네이버 종목 통합정보 API의 동일업종 비교 종목 목록에서 자기 자신을 뺀
    동종업계 대표 종목명을 최대 max_peers개 반환한다(2026-09-17 추가 - 회장님
    요청: "종목명을 직접 언급한 기사가 없어도, 업종·산업 흐름으로 상승 이유를
    유추할 수 있지 않냐"). 업종명 자체를 주는 필드는 못 찾았지만, 동일업종
    대표 종목명(예: 한양디지텍 -> 삼성전자·SK하이닉스)은 업종 뉴스를 검색할
    키워드로 쓸 수 있다."""
    try:
        r = requests.get(
            f"https://m.stock.naver.com/api/stock/{ticker}/integration",
            headers=HEADERS, timeout=10,
        )
        r.raise_for_status()
        peers = r.json().get("industryCompareInfo") or []
        return [p["stockName"] for p in peers if p.get("itemCode") != ticker and p.get("stockName")][:max_peers]
    except Exception as e:
        print(f"    [동종업계 조회 오류] {ticker}: {e}")
        return []


def build_industry_context_prompt(name: str, ticker: str, date_str: str, change_pct: float,
                                  peer_names: list[str], articles: list[dict]) -> str:
    """종목명을 직접 언급한 기사가 하나도 없을 때, 동종업계 대표 종목명으로
    찾은 업종 전반 뉴스를 근거로 "업종 맥락 참고"용 문단을 만든다. 반드시
    "확인된 사실"이 아니라 "추정 맥락"임을 스스로 명시하게 강제한다 - 종목명이
    기사에 없는데 인과관계를 단정하면 근거 없는 뇌피셜이 되기 때문(증권
    콘텐츠 특성상 이 구분이 특히 중요)."""
    peers_text = ", ".join(peer_names)
    arts_text = "\n".join(
        f"[기사 {i}] {a['title']}\n{a['summary']}"
        for i, a in enumerate(articles, 1)
    )
    return f"""당신은 한국 주식 전문 애널리스트입니다.
아래 종목은 오늘 +{change_pct:.2f}% 상승했지만, 이 종목명을 직접 언급한 기사는
찾지 못했습니다. 대신 동종업계 대표 종목({peers_text})을 키워드로 검색한
업종 전반 뉴스를 아래에 제공합니다.

종목: {name} ({ticker})
날짜: {date_str}
동종업계: {peers_text}

=== 업종 전반 기사 (이 종목명이 직접 언급되지 않았을 수 있음) ===
{arts_text}

[industryContext]
위 기사들이 {name}을(를) 직접 언급하지 않는다는 점을 분명히 하면서, 이 종목이
속한 업종에서 어떤 흐름이 있었는지만 요약하세요.
- "{name}이(가) 이 뉴스 때문에 올랐다"처럼 확정된 인과관계로 서술하지 마세요.
- "~업종 전반에 이런 흐름이 있었고, {name}도 같은 업종에 속해 있어 관련 가능성이
  있다" 정도의 문장으로, 추정임을 끝까지 유지하세요.
- 기사에 없는 계약·수주·실적 수치는 절대 지어내지 마세요.
- 150자 이상 250자 이내로 작성하세요.
"""


def analyze_stock(client, name: str, ticker: str, date_str: str,
                  change_pct: float, articles: list[dict],
                  technicals: dict | None = None,
                  is_weekly: bool = False) -> tuple[str, str]:
    # 2026-09-17 추가(회장님 요청 - "상승 이유를 쓸 때 이 회사가 일단 무엇을
    # 하는 회사인지, 주요 매출을 어디서 내는지도 같이 붙여달라"). 뉴스 유무와
    # 무관하게 항상 맨 앞에 붙인다 - 사업 내용은 오늘 상승과 별개로 항상
    # 유효한 배경 정보이기 때문. LLM이 회사 소개를 지어내게 하지 않고, 정적인
    # 공식 기업개요 문구(fetch_company_overview)를 그대로 인용한다.
    overview = fetch_company_overview(ticker)
    overview_prefix = f"[사업개요] {overview}\n\n" if overview else ""

    if not articles:
        # 2026-09-17 수정: 뉴스가 없으면 chartAnalysis까지 통째로 ""로 반환하고
        # 있었다(회장님 발견 - "몇몇 종목은 상승이유와 차트분석 자료가 아예
        # 없다"). 차트 분석은 뉴스가 아니라 technicals(OHLCV)만으로 만들 수
        # 있고, build_chart_only_prompt()가 이미 이 용도로 만들어져 있었는데
        # (2026-08-07) 정작 매일 도는 이 함수에는 연결이 안 돼 있어, 이후
        # patch_gainer_fields.py 등으로 매번 수동 백필해야 했다. 이제 여기서
        # 바로 채운다.
        chart_prompt = build_chart_only_prompt(name, ticker, date_str, change_pct, technicals, is_weekly)
        chart_text = call_groq_with_retry(client, chart_prompt)
        chart = parse_chart_only_response(chart_text) if chart_text else ""

        # 2026-09-17 추가: 종목명 뉴스가 전혀 없어도, 동종업계 뉴스로 업종
        # 맥락은 참고용으로 붙여본다(회장님 요청). "확인된 사실"인 rise_reason
        # 원문과는 명확히 분리해서, 별도 라벨을 붙인 문단으로만 덧붙인다.
        rise_reason = f"{name}에 대한 뉴스 기사를 수집하지 못했습니다."
        peer_names = fetch_industry_peers(ticker)
        if peer_names:
            industry_articles = []
            for peer in peer_names:
                industry_articles.extend(
                    fetch_naver_general_news(peer, date_str, max_articles=5, days_before=3, days_after=0)
                )
            if industry_articles:
                prompt = build_industry_context_prompt(name, ticker, date_str, change_pct,
                                                       peer_names, industry_articles[:8])
                text = call_groq_with_retry(client, prompt)
                context = ""
                if text:
                    m = re.search(r"\[industryContext\](.*?)$", text, re.DOTALL)
                    context = m.group(1).strip() if m else text.strip()
                if context:
                    rise_reason += f"\n\n[업종 맥락 참고 - {name}을(를) 직접 언급한 기사는 없음] {context}"
        return overview_prefix + rise_reason, chart
    prompt = build_analysis_prompt(name, ticker, date_str, change_pct, articles, technicals, is_weekly)
    text = call_groq_with_retry(client, prompt)
    rise, chart = parse_analysis_response(text)
    return overview_prefix + rise, chart


# ─── 거래대금 상위(volumeStocks) 수집 ────────────────────────────────────────

def fetch_investor_netbuy(ticker: str, close: int, target_date: str | None = None,
                           trade_amount: int | None = None) -> dict:
    """네이버 모바일 API에서 외국인·기관·개인 순매수량(주)을 읽어 각 날짜의
    실제 종가와 곱해 순매수 금액(원)을 계산한다.

    2026-09-15 전면 교체: 기존 frgn.naver 페이지가 (상승률/거래대금 상위
    페이지와 동일하게) Next.js SPA로 개편되며 서버 렌더링 <table>이 사라져
    항상 "표 구조가 예상과 다름"만 반환하고 있었다(회장님이 브라우저
    개발자도구로 실제 API 호출을 캡처해 주셔서 발견). 이 API는 개인
    순매수량도 직접 주므로(예전엔 -(기관+외국인) 역산값을 썼음 - 실제로는
    "기타법인" 등 다른 투자자 구분도 있어 정확히 맞아떨어지지 않는 근사였다),
    이제 세 값 다 실측치를 그대로 쓴다. 행마다 그날 종가도 함께 주므로
    (예전엔 오늘 종가 하나로 과거 행까지 계산해 약간의 오차가 있었음)
    더 정확해졌다.

    target_date(YYYY-MM-DD)를 주면 그 날짜 행을 찾는다(pageSize=60이면
    약 3개월 전까지 커버 - 과거 데이터 백필용). 생략하면 최신(1행)을
    반환한다(일일 자동 실행용)."""
    try:
        r = requests.get(
            f"https://m.stock.naver.com/api/stock/{ticker}/trend",
            params={"tradeType": "KRX", "startIdx": 0, "pageSize": 60 if target_date else 5},
            headers=HEADERS, timeout=10,
        )
        r.raise_for_status()
        rows = r.json()
        target_biz = target_date.replace("-", "") if target_date else None
        for row in rows:
            if target_biz and row.get("bizdate") != target_biz:
                continue
            try:
                row_close = int(row["closePrice"].replace(",", ""))
                inst_shares = int(row["organPureBuyQuant"].replace(",", "").replace("+", ""))
                frgn_shares = int(row["foreignerPureBuyQuant"].replace(",", "").replace("+", ""))
                indiv_shares = int(row["individualPureBuyQuant"].replace(",", "").replace("+", ""))
            except (KeyError, ValueError):
                continue
            # 정합성 검사: 순매매량(주)은 그날 총거래량을 넘을 수 없다(과거
            # 표 선택 버그 때와 같은 이유로 유지 - 값을 지어내지 않기 위함).
            if trade_amount and row_close:
                implied_volume = trade_amount / row_close
                if (abs(inst_shares) > implied_volume * 1.5 or abs(frgn_shares) > implied_volume * 1.5
                        or abs(indiv_shares) > implied_volume * 1.5):
                    print(f"    [순매수 이상치] {ticker} {row.get('bizdate')}: 순매매량이 추정 총거래량({implied_volume:.0f}주)을 초과 - 저장 안 함")
                    return {"individual": 0, "institution": 0, "foreign": 0}
            return {
                "individual": indiv_shares * row_close,
                "institution": inst_shares * row_close,
                "foreign": frgn_shares * row_close,
            }
    except Exception as e:
        print(f"    [순매수 수집 오류] {ticker}: {e}")
    return {"individual": 0, "institution": 0, "foreign": 0}


def fetch_prev_volume_stocks(date_str: str) -> dict:
    """Supabase에서 date_str보다 이전인 가장 최근 trade_date의 volume_stocks를
    ticker 기준으로 조회해 {ticker: {rank, tradeAmount}} 형태로 반환. 오늘 것과
    비교해 전일 순위·거래대금을 낸다.

    2026-09-16 date_str 인자 추가 + trade_date=lt.{date_str} 조건 추가: 예전엔
    "테이블에서 가장 최근 trade_date"를 무조건 전일로 봤는데, 그날 워크플로가
    두 번 도는 경우(그날 예약 실행이 지연되다 수동 실행 뒤에 뒤늦게 또 발동한
    사고 - 회장님이 "오늘 순위와 전일 순위가 모두 똑같다"고 지적해서 발견)
    이미 저장된 "오늘" 자신의 행을 전일로 착각해 순위·거래대금이 전부 자기
    자신과 100% 일치하는 채로 저장됐었다."""
    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    try:
        r = requests.get(
            f"{url}/rest/v1/volume_stocks?select=trade_date,rank,ticker,trade_amount"
            f"&trade_date=lt.{date_str}&order=trade_date.desc,rank.asc&limit=10",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            timeout=15,
        )
        r.raise_for_status()
        rows = r.json()
        if not rows:
            return {}
        latest_date = rows[0]["trade_date"]
        return {row["ticker"]: {"rank": row["rank"], "tradeAmount": row["trade_amount"]}
                for row in rows if row["trade_date"] == latest_date}
    except Exception as e:
        print(f"  [전일 거래대금 조회 오류] {e}")
        return {}


def fetch_kiwoom_fallback_volume() -> list[dict]:
    """2026-10-19 추가 - fetch_kiwoom_fallback_gainers와 같은 이유(KRX Open API의
    당일 발표 지연 한계)로, 거래대금 상위도 키움을 2차 플랜B로 쓴다."""
    try:
        import kiwoom_client
        stocks = kiwoom_client.fetch_volume_stocks(top_n=2900)
        if stocks:
            print(f"  [대체소스] 네이버 API 응답이 비어있어 키움 API(ka10032)로 대체합니다: "
                  f"거래대금 {len(stocks)}개 확보")
        return stocks
    except Exception as e:
        print(f"  [대체소스 실패] 키움 API 거래대금: {e}")
        return []


def fetch_volume_stocks(date_str: str) -> list[dict]:
    """KOSPI+KOSDAQ 합산 거래대금 상위 10종목 반환. date_str은 이번에 저장할
    trade_date - fetch_prev_volume_stocks()가 "전일"을 찾을 때 이 날짜 자신을
    제외하기 위해 필요하다(같은 날 워크플로가 중복 실행되는 경우 대비).

    수집 방식 연혁(과거 버그 기록):
    - 2026-08-08: sise_quant.naver의 tds[5](거래량)를 tradeAmount로 잘못 읽던
      버그 수정(tds[6]로 교체) - 이 페이지가 거래량순 정렬이라 여전히 저가
      레버리지 ETF가 상위를 독점하는 문제가 있어, 한 페이지 전체를 모아
      거래대금으로 재정렬하는 방식을 씀.
    - 2026-09-15: sise_quant.naver/sise_quant_ksdaq.naver 자체가 (상승률
      페이지와 동일하게) Next.js SPA로 개편되며 서버 렌더링 <table>이
      사라져 파싱 결과가 항상 0개가 됨(회장님이 "9/10부터 거래대금 상위가
      이상하다"고 지적해서 발견 - 실제로는 9/13·9/14가 통째로 빈 데이터).
      회장님이 브라우저 개발자도구로 실제 API 호출(stock.naver.com/api/
      domestic/market/stock/default)을 캡처해 주셔서 교체. 이 API에도
      "거래대금 상위" 전용 정렬 옵션은 없다(orderType 유효값 목록을
      400 에러 응답에서 확인: quantTop은 거래량 상위였음 - 예전과 같은
      함정). pageSize를 크게 줘서(3000) 전 종목을 받아온 뒤 tradeAmount로
      직접 재정렬하는, 예전과 같은 전략을 그대로 적용."""
    stocks = []
    try:
        r = requests.get(
            "https://stock.naver.com/api/domestic/market/stock/default",
            params={"tradeType": "KRX", "marketType": "ALL", "orderType": "quantTop",
                    "startIdx": 0, "pageSize": 3000},
            headers=HEADERS, timeout=20,
        )
        r.raise_for_status()
        for item in r.json():
            ticker = item.get("itemcode", "")
            # 2026-12-29: collect_gainers.fetch_top_gainers()와 같은 이유로 숫자 전용
            # 제한을 풀었다(신규상장 등 숫자+영문 혼합 코드가 통째로 빠지는 문제).
            if len(ticker) != 6:
                continue
            try:
                close = int(item["nowPrice"])
                change_pct = float(item["prevChangeRate"])
                trade_amount = int(item["tradeAmount"])
                price_change = int(item["prevChangePrice"])
            except (KeyError, ValueError, TypeError):
                continue
            stocks.append({
                "ticker": ticker,
                "name": item.get("itemname", ""),
                "close": close,
                "changePct": change_pct,
                "tradeAmount": trade_amount,
                "priceChange": price_change,
                "naverUrl": f"https://finance.naver.com/item/main.naver?code={ticker}",
            })
    except Exception as e:
        print(f"  [거래대금 수집 오류] {e}")

    if not stocks:
        stocks = fetch_kiwoom_fallback_volume()
        for s in stocks:
            s["naverUrl"] = f"https://finance.naver.com/item/main.naver?code={s['ticker']}"
    if not stocks:
        print("  [대체소스] 네이버 API 응답이 비어있어 KRX 정식 시세로 대체합니다: 거래대금")
        stocks = fetch_krx_day_all(date_str.replace("-", ""))
        for s in stocks:
            s["naverUrl"] = f"https://finance.naver.com/item/main.naver?code={s['ticker']}"

    # 거래대금 내림차순 정렬, 상위 10개(ETF/ETN/우선주/스팩/리츠/관리종목 제외 -
    # get_daily_top10과 같은 classify_excluded 기준을 적용한다. 2026-12-29 추가:
    # 그 전까지 이 랭킹에는 티커 형식 필터 말고는 아무 제외 기준이 없었다.)
    seen = set()
    top10 = []
    for s in sorted(stocks, key=lambda x: x["tradeAmount"], reverse=True):
        if s["ticker"] in seen:
            continue
        seen.add(s["ticker"])
        reason = classify_excluded(s["ticker"], s["name"], base_dd=date_str.replace("-", ""))
        if reason:
            print(f"  [제외] {s['name']} ({s['ticker']}) - {reason}")
            continue
        top10.append(s)
        if len(top10) >= 10:
            break
    if len(top10) < 10:
        print(f"  [경고] 제외 처리 후 {len(top10)}개만 확보됨 (10개 미달)")

    prev = fetch_prev_volume_stocks(date_str)
    for i, s in enumerate(top10, 1):
        s["rank"] = i
        p = prev.get(s["ticker"])
        s["prevRank"] = p["rank"] if p else None
        s["prevTradeAmount"] = p["tradeAmount"] if p else None
        s["investors"] = fetch_investor_netbuy(s["ticker"], s["close"], trade_amount=s.get("tradeAmount"))
        time.sleep(0.3)
    return top10


# ─── 메인 파이프라인 ──────────────────────────────────────────────────────────

def run_daily(client, date_str: str):
    print(f"\n[당일 리포트] {date_str}")

    # 원본 후보 저장 (이번 주 토요일 주간 리포트가 나중에 실제 값으로 복리
    # 계산할 수 있게 - get_weekly_top10() 참고). daily 리포트 자체와는 무관.
    # 2026-08-17: 상한가 종목이 sise_rise에 안 잡히는 버그 수정과 함께,
    # 주간 리포트 계산용 원본에도 상한가 종목을 포함시킨다(안 그러면
    # 이 raw_top_candidates를 읽는 주간 복리 계산도 계속 틀리게 됨).
    kospi_raw = fetch_top_gainers("KOSPI", top_n=100)
    kosdaq_raw = fetch_top_gainers("KOSDAQ", top_n=100)
    if not kospi_raw or not kosdaq_raw:
        raise RuntimeError(
            f"원본 후보 수집 실패(KOSPI {len(kospi_raw)}개, KOSDAQ {len(kosdaq_raw)}개) - "
            "네이버 API 응답이 비어있음. 조용히 빈 데이터를 저장하는 대신 실행을 실패 처리한다."
        )
    save_raw_candidates(date_str, kospi_raw, kosdaq_raw)

    print("1. 상승률 상위 10종목 수집 중...")
    gainers = get_daily_top10(date_str)
    print(f"   → {len(gainers)}개 수집 완료")
    if len(gainers) < 10:
        raise RuntimeError(
            f"상승률 Top10 수집 실패({len(gainers)}개만 확보) - "
            "2026-09-12 사고(9/10~9/12 조용히 빈 데이터 저장)가 재발하지 않도록 여기서 중단한다."
        )

    print("2. 거래대금 상위 10종목 수집 중...")
    volume_stocks = fetch_volume_stocks(date_str)
    print(f"   → {len(volume_stocks)}개 수집 완료")
    if len(volume_stocks) < 10:
        raise RuntimeError(
            f"거래대금 상위 수집 실패({len(volume_stocks)}개만 확보) - "
            "2026-09-15 사고(네이버 API 응답이 비어 조용히 빈 데이터만 저장됨)가 재발하지 않도록 여기서 중단한다."
        )

    print("3. 종목별 OHLCV·뉴스·분석 진행 중...")
    for g in gainers:
        name, ticker = g["name"], g["ticker"]
        print(f"\n  [{g['rank']}] {name} ({ticker}) +{g['changePct']:.2f}%")

        # OHLCV (200일 수집 - 최근 60일 캔들 저장 + 그 60일 전체 구간에서
        # ma120선이 끊기지 않게 하려면 앞쪽 여유분 120일 이상이 더 필요함)
        ohlcv = fetch_ohlcv(ticker, count=400)  # 52주(365일) 계산용으로 넉넉히 - 다른 지표는 최근 200개만 사용
        g["ohlcv"] = ohlcv[-60:] if len(ohlcv) > 60 else ohlcv  # 최근 60일만 저장
        g["technicals"] = calc_technicals(ohlcv[-200:], g["close"], g.get("volume", 0),
                                          ohlcv_52w=ohlcv, date_str=date_str)
        g["technicals"]["maLines"] = calc_ma_lines(ohlcv, window=60)
        g["w52High"] = g["technicals"]["w52High"]
        g["w52Low"] = g["technicals"]["w52Low"]
        g["financials"] = fetch_financials(ticker)
        g["naverUrl"] = f"https://finance.naver.com/item/main.naver?code={ticker}"
        time.sleep(0.3)

        # 뉴스 (당일 → 1주일 → 2주일 → 1개월 순으로 확장 검색)
        print(f"     뉴스 수집 중...")
        articles, stage = fetch_stock_news_staged(ticker, name, date_str, max_articles=15)
        print(f"     → 기사 {len(articles)}개 ({stage})")
        g["news"] = news_to_dicts(articles, date_str, stage=stage)

        # Groq 분석
        print(f"     Groq 분석 중...")
        rise, chart = analyze_stock(client, name, ticker, date_str, g["changePct"], articles,
                                    technicals=g["technicals"])
        g["riseReason"] = rise
        g["chartAnalysis"] = chart
        time.sleep(1)

    return {
        "date": date_str,
        "updatedAt": datetime.now(KST).isoformat(),
        "gainers": gainers,
        "volumeStocks": volume_stocks,
    }


def run_weekly(client, date_str: str, from_date: str, to_date: str):
    print(f"\n[주간 리포트] {date_str} ({from_date} ~ {to_date})")
    print("1. 주간 상승률 상위 10종목 수집 중...")
    gainers = get_weekly_top10(from_date, to_date)
    print(f"   → {len(gainers)}개 수집 완료")

    print("2. 거래대금 상위 10종목 수집 중...")
    volume_stocks = fetch_volume_stocks(date_str)

    print("3. 종목별 OHLCV·뉴스·분석 진행 중...")
    for g in gainers:
        name, ticker = g["name"], g["ticker"]
        print(f"\n  [{g['rank']}] {name} ({ticker}) 주간 +{g['changePct']:.2f}%")
        ohlcv = fetch_ohlcv(ticker, count=400)  # 52주(365일) 계산용으로 넉넉히 - 다른 지표는 최근 200개만 사용
        g["ohlcv"] = ohlcv[-60:] if len(ohlcv) > 60 else ohlcv
        g["technicals"] = calc_technicals(ohlcv[-200:], g["close"], g.get("volume", 0),
                                          ohlcv_52w=ohlcv, date_str=date_str)
        g["technicals"]["maLines"] = calc_ma_lines(ohlcv, window=60)
        g["w52High"] = g["technicals"]["w52High"]
        g["w52Low"] = g["technicals"]["w52Low"]
        g["financials"] = fetch_financials(ticker)
        g["naverUrl"] = f"https://finance.naver.com/item/main.naver?code={ticker}"
        time.sleep(0.3)

        articles, stage = fetch_stock_news_staged(ticker, name, to_date, max_articles=15)
        print(f"     기사 {len(articles)}개 ({stage})")
        g["news"] = news_to_dicts(articles, to_date, stage=stage)

        rise, chart = analyze_stock(client, name, ticker, date_str, g["changePct"], articles,
                                    technicals=g["technicals"], is_weekly=True)
        g["riseReason"] = rise
        g["chartAnalysis"] = chart
        time.sleep(1)

    return {
        "date": date_str,
        "type": "weekly",
        "weekRange": f"{from_date} ~ {to_date}",
        "updatedAt": datetime.now(KST).isoformat(),
        "gainers": gainers,
        "volumeStocks": volume_stocks,
    }


def supabase_upsert(table: str, rows: list[dict], on_conflict: str):
    """Supabase REST로 upsert(service_role key, RLS 우회). 실패하면 예외를 던진다 -
    부분 실패한 데이터가 조용히 누락되는 것을 막기 위해 여기서 멈춘다."""
    if not rows:
        return
    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    r = requests.post(
        f"{url}/rest/v1/{table}?on_conflict={on_conflict}",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
        json=rows,
        timeout=30,
    )
    if not r.ok:
        raise RuntimeError(f"Supabase {table} upsert 실패 {r.status_code}: {r.text}")
    print(f"[supabase] {table} {len(rows)}행 upsert 완료")


def gainer_to_row(date_str: str, g: dict, report_type: str,
                   week_start: str | None, week_end: str | None) -> dict:
    return {
        "trade_date": date_str,
        "rank": g["rank"],
        "report_type": report_type,
        "week_start": week_start,
        "week_end": week_end,
        "ticker": g["ticker"],
        "name": g["name"],
        "close": g["close"],
        "change_pct": g["changePct"],
        "trade_amount": g.get("tradeAmount"),
        "ohlcv": g.get("ohlcv", []),
        "technicals": g.get("technicals"),
        "financials": g.get("financials", {}),
        "news": g.get("news", []),
        "rise_reason": g.get("riseReason", ""),
        "chart_analysis": g.get("chartAnalysis", ""),
        "updated_at": datetime.now(KST).isoformat(),
    }


def volume_to_row(date_str: str, v: dict) -> dict:
    return {
        "trade_date": date_str,
        "rank": v["rank"],
        "ticker": v["ticker"],
        "name": v["name"],
        "close": v["close"],
        "change_pct": v["changePct"],
        "trade_amount": v["tradeAmount"],
        "naver_url": v.get("naverUrl"),
        "investors": v.get("investors"),
        "prev_rank": v.get("prevRank"),
        "price_change": v.get("priceChange"),
        "prev_trade_amount": v.get("prevTradeAmount"),
        "updated_at": datetime.now(KST).isoformat(),
    }


def already_collected(date_str: str, report_type: str) -> bool:
    """daily_gainers에 이 날짜·리포트 종류가 이미 저장돼 있는지 확인한다.

    2026-09-16 추가: 그날 예약(cron) 실행이 지연되다가, 회장님이 수동으로
    먼저 돌린 뒤 뒤늦게 원래 예약 실행까지 또 발동해 같은 날짜가 두 번
    수집된 사고 이후 추가(회장님 요청 - "중복 실행 스킵 가드"). 무인 자동
    실행(main()의 unattended 분기)에서만 쓰고, 사람이 --date/--mode로 명시
    지정한 수동 재실행/백필은 의도된 것이므로 막지 않는다."""
    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    try:
        r = requests.get(
            f"{url}/rest/v1/daily_gainers"
            f"?select=trade_date&trade_date=eq.{date_str}&report_type=eq.{report_type}&limit=1",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            timeout=15,
        )
        r.raise_for_status()
        return len(r.json()) > 0
    except Exception as e:
        print(f"  [중복 실행 확인 오류] {e} - 확인 실패 시 안전하게 계속 진행한다")
        return False


def save_to_supabase(date_str: str, entry: dict, report_type: str,
                      week_start: str | None, week_end: str | None):
    gainer_rows = [gainer_to_row(date_str, g, report_type, week_start, week_end)
                    for g in entry["gainers"]]
    supabase_upsert("daily_gainers", gainer_rows, "trade_date,rank,report_type")

    volume_rows = [volume_to_row(date_str, v) for v in entry["volumeStocks"]]
    supabase_upsert("volume_stocks", volume_rows, "trade_date,rank")


def main():
    load_env()
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        print("[오류] GROQ_API_KEY가 없습니다. .env.local에 추가해 주세요.")
        sys.exit(1)
    if not os.environ.get("SUPABASE_URL") or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("[오류] SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY가 없습니다. .env.local에 추가해 주세요.")
        sys.exit(1)

    client = Groq(api_key=api_key, max_retries=0)

    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=None, help="리포트 날짜 (기본: 오늘, YYYY-MM-DD)")
    parser.add_argument("--mode", choices=["daily", "weekly", "auto"], default=None,
                        help="daily=당일, weekly=주간, auto=요일만으로 판단(구버전 방식). "
                             "생략 시(무인/자동 실행) KRX 거래일 캘린더(krx_calendar)로 "
                             "오늘 발행 여부·daily/weekly 모드를 자동 결정한다.")
    args = parser.parse_args()

    # --date/--mode를 둘 다 명시하지 않은 경우 = 무인 자동 실행(예: GitHub Actions
    # 크론)으로 간주하고, KRX 거래일 캘린더 기준으로 "오늘 실행 여부"와
    # "daily/weekly 모드"를 자동으로 결정한다. (Task 1 요구사항)
    # --date 또는 --mode를 명시하면(수동 실행/백필) 기존 동작을 그대로 유지한다.
    unattended = args.date is None and args.mode is None

    week_start = week_end = None

    if unattended:
        now_kst = datetime.now(KST)
        if (now_kst.hour, now_kst.minute) < (15, 30):
            print(f"[skip] {now_kst:%Y-%m-%d %H:%M} KST는 장 마감(15:30) 전입니다. 예약 실행이 "
                  "자정 전후로 밀려 들어오면 전날 시세를 당일 날짜로 잘못 저장하므로 중단합니다.")
            return
        date_str = now_kst.strftime("%Y-%m-%d")
        trigger = get_weekly_report_trigger(date_str)
        if not trigger["shouldRun"]:
            print(f"[skip] {date_str}: KRX 거래일 캘린더 기준 오늘은 발행일이 아닙니다 "
                  f"(mode={trigger['mode']}). 개장일이 아니거나, 주간 리포트 발행 트리거일이 "
                  f"아직 아닙니다.")
            return
        mode = trigger["mode"]
        weekday = datetime.strptime(date_str, "%Y-%m-%d").weekday()
        if mode == "weekly":
            week_start, week_end = trigger["weekStart"], trigger["weekEnd"]
            print(f"[자동 판단] {date_str} → weekly 모드 (주간 구간 {week_start} ~ {week_end})")
        else:
            print(f"[자동 판단] {date_str} → daily 모드")

        if already_collected(date_str, mode):
            print(f"[skip] {date_str}({mode})는 이미 수집·저장돼 있습니다 - "
                  "예약 실행 지연 후 중복 발동 등으로 같은 날짜가 두 번 도는 것을 막기 위해 "
                  "여기서 중단합니다. 재수집이 필요하면 --date/--mode를 명시해 수동 실행하세요.")
            return
    else:
        date_str = args.date or datetime.now(KST).strftime("%Y-%m-%d")
        weekday = datetime.strptime(date_str, "%Y-%m-%d").weekday()  # 0=월, 6=일

        mode = args.mode or "auto"
        if mode == "auto":
            mode = "weekly" if weekday == 5 else "daily"  # 토요일=주간 (구버전 단순 판단)

        if mode == "weekly":
            # 주간: 해당 주의 월~금 (구버전 방식 - 캘린더 미고려, 하위호환용)
            dt = datetime.strptime(date_str, "%Y-%m-%d")
            mon = dt - timedelta(days=dt.weekday())
            fri = mon + timedelta(days=4)
            week_start, week_end = mon.strftime("%Y-%m-%d"), fri.strftime("%Y-%m-%d")

    try:
        if mode == "daily":
            if not unattended and weekday >= 5:
                print(f"[skip] {date_str}은 주말입니다. --mode daily 강제 실행이 아니면 건너뜁니다.")
                return
            entry = run_daily(client, date_str)
        else:
            entry = run_weekly(client, date_str, week_start, week_end)
    except GroqQuotaExhausted as e:
        # 여기서 멈추면 Supabase upsert는 실행되지 않는다 - 부분적으로만
        # 분석된 데이터를 저장하지 않기 위함. 워크플로우는 실패로 표시되고,
        # 사람이 할당량 회복 후 "Run workflow"로 직접 다시 실행해야 한다.
        print(f"\n[중단] {e}")
        sys.exit(1)

    save_to_supabase(date_str, entry, mode, week_start, week_end)
    print("\n완료!")


if __name__ == "__main__":
    main()
