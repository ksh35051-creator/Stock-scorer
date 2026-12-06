"""
GitHub Actions(해외 서버)에서 데이터 출처 접속이 되는지 확인하는 스크립트.
앱이 실제로 쓰는 data_sources.py 함수를 그대로 호출한다.

- DART_API_KEY 환경변수(GitHub Secret)가 있으면: 상장사 목록 + 재무제표까지 실제로 받아본다.
- 없으면: 인증키 없이 OpenDART에 요청해 '서버가 응답하는지'만 확인한다.
"""
import os
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import data_sources as ds  # noqa: E402

CODE = "005930"  # 삼성전자
results = []


def check(name, fn):
    try:
        msg = fn()
        results.append((name, True, msg))
    except Exception as e:  # noqa: BLE001
        results.append((name, False, f"{type(e).__name__}: {e}"))


def naver_fchart():
    url = (f"https://fchart.stock.naver.com/sise.nhn?symbol={CODE}"
           "&timeframe=day&count=800&requestType=0")
    res = requests.get(url, headers=ds.HEADERS, timeout=15)
    res.raise_for_status()
    df = ds.parse_fchart_xml(res.text)
    if len(df) < 500:
        raise RuntimeError(f"HTTP {res.status_code}, 일봉 {len(df)}개만 받음. 응답 앞부분: {res.text[:200]!r}")
    return f"HTTP {res.status_code}, 일봉 {len(df)}개, 마지막 {df.index[-1]:%Y-%m-%d} 종가 {df['close'].iloc[-1]:,.0f}"


def naver_frgn():
    url = f"https://finance.naver.com/item/frgn.naver?code={CODE}&page=1"
    res = requests.get(url, headers=ds.HEADERS, timeout=15)
    res.raise_for_status()
    res.encoding = "euc-kr"
    html = res.text
    info = (f"HTTP {res.status_code}, 길이 {len(html):,}자, <table> {html.count('<table')}개, "
            f"'외국인' 포함 {'외국인' in html}, '기관' 포함 {'기관' in html}")
    print("[수급 진단]", info)
    print("[수급 진단] 응답 앞부분:", repr(html[:300]))
    try:
        df = ds.parse_frgn_html(html)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"{info} → 표 해석 실패: {type(e).__name__}: {e}") from e
    if df.empty:
        raise RuntimeError(f"{info} → 기관·외국인 표를 찾지 못함")
    nb, msg = ds.get_net_buy_20d(CODE)
    if nb is None:
        raise RuntimeError(f"1페이지 {len(df)}행은 읽었으나 20일 합계 실패: {msg}")
    return f"HTTP {res.status_code}, 1페이지 {len(df)}행, 20일 기관+외국인 순매수 {nb:,.0f}주"


def where():
    j = requests.get("https://ipinfo.io/json", timeout=10).json()
    return f"{j.get('country')} {j.get('region')} {j.get('city')} ({j.get('org')})"


def probe_alternatives():
    """해외에서 수급 페이지가 다르게 나올 때 쓸 수 있는 다른 경로를 살펴본다(통과/실패에는 안 넣음)."""
    import json
    import re
    urls = [
        f"https://m.stock.naver.com/api/stock/{CODE}/trend?pageSize=20",
        f"https://m.stock.naver.com/api/stock/{CODE}/trend",
        f"https://api.stock.naver.com/stock/{CODE}/trend?pageSize=20",
    ]
    for u in urls:
        try:
            r = requests.get(u, headers=ds.HEADERS, timeout=15)
            print(f"[대안] {u}\n       HTTP {r.status_code}, 길이 {len(r.text):,}, 앞부분: {r.text[:500]!r}")
        except Exception as e:  # noqa: BLE001
            print(f"[대안] {u}\n       오류 {type(e).__name__}: {e}")
    r = requests.get(f"https://finance.naver.com/item/frgn.naver?code={CODE}&page=1",
                     headers=ds.HEADERS, timeout=15)
    html = r.content.decode("utf-8", "replace")
    print("[대안] frgn 최종 URL:", r.url, "| utf-8 해석 시 '외국인' 포함:", "외국인" in html,
          "| __NEXT_DATA__:", "__NEXT_DATA__" in html)
    m = re.search(r'<title>(.*?)</title>', html)
    print("[대안] frgn 제목:", m.group(1) if m else None)
    for kw in ("foreign", "organ", "Foreign", "institution"):
        i = html.find(kw)
        if i >= 0:
            print(f"[대안] '{kw}' 주변:", repr(html[max(0, i - 150):i + 250]))
            break
    _ = json


def dart():
    key = os.environ.get("DART_API_KEY", "").strip()
    if not key:
        res = requests.get(f"{ds.DART}/list.json", params={"crtfc_key": "x" * 40}, timeout=15)
        res.raise_for_status()
        j = res.json()
        return (f"(인증키 없이 접속만 확인) HTTP {res.status_code}, "
                f"status={j.get('status')} message={j.get('message')}")
    corps = ds.load_corp_list(key, force=True)
    row = corps[corps["stock_code"] == CODE].iloc[0]
    year, rc, df, fs = ds.latest_report(key, row["corp_code"])
    return (f"상장사 {len(corps):,}개, 삼성전자 {year}년 {ds.REPORT_NAME[rc]}"
            f"({'연결' if fs == 'CFS' else '별도'}) 계정 {len(df)}개")


try:
    print("[실행 서버 위치]", where())
except Exception as e:  # noqa: BLE001
    print("[실행 서버 위치] 확인 실패:", e)

check("네이버 시세 (fchart.stock.naver.com)", naver_fchart)
check("네이버 수급 (finance.naver.com/item/frgn.naver)", naver_frgn)
try:
    probe_alternatives()
except Exception as e:  # noqa: BLE001
    print("[대안] 확인 실패:", e)

check("OpenDART (opendart.fss.or.kr)", dart)

print()
for name, ok, msg in results:
    print(f"{'✅ 통과' if ok else '❌ 실패'}  {name}\n      {msg}")
sys.exit(0 if all(ok for _, ok, _ in results) else 1)
