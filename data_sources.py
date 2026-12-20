"""
데이터 수집
- 시세(일봉):        네이버 차트 데이터 (수정주가)
- 기관·외국인 수급:  네이버 금융 '외국인·기관 순매매' 페이지
- 재무제표·주식수:   금융감독원 OpenDART API (인증키 필요)
"""
from __future__ import annotations

import ast
import io
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import pandas as pd
import requests

from scoring import Fundamentals

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Referer": "https://finance.naver.com/",
}
DART = "https://opendart.fss.or.kr/api"
CACHE_DIR = Path(__file__).parent / ".cache"
CACHE_DIR.mkdir(exist_ok=True)


class DataError(Exception):
    pass


def _num(s) -> Optional[float]:
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return None if s != s else float(s)  # NaN → None
    s = str(s).strip().replace(",", "").replace("+", "")
    if s in ("", "-", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


# ──────────────────────────────────────────────────────────────
# 시세
# ──────────────────────────────────────────────────────────────
def parse_fchart_xml(text: str) -> pd.DataFrame:
    rows = re.findall(r'<item data="([^"]+)"', text)
    recs = []
    for r in rows:
        p = r.split("|")
        if len(p) < 6:
            continue
        recs.append({"date": pd.to_datetime(p[0]), "open": _num(p[1]), "high": _num(p[2]),
                     "low": _num(p[3]), "close": _num(p[4]), "volume": _num(p[5])})
    df = pd.DataFrame(recs)
    if df.empty:
        return df
    return df.dropna(subset=["close"]).set_index("date").sort_index()


def parse_front_api(text: str) -> pd.DataFrame:
    """m.stock.naver.com front-api 응답: [['날짜','시가','고가','저가','종가','거래량',...], [...]]"""
    data = ast.literal_eval(text.strip())
    recs = []
    for row in data[1:]:
        recs.append({"date": pd.to_datetime(str(row[0])), "open": _num(row[1]), "high": _num(row[2]),
                     "low": _num(row[3]), "close": _num(row[4]), "volume": _num(row[5])})
    return pd.DataFrame(recs).set_index("date").sort_index()


def get_prices(code: str, days: int = 800) -> pd.DataFrame:
    errors = []
    try:
        url = (f"https://fchart.stock.naver.com/sise.nhn?symbol={code}"
               f"&timeframe=day&count={days}&requestType=0")
        res = requests.get(url, headers=HEADERS, timeout=10)
        res.raise_for_status()
        df = parse_fchart_xml(res.text)
        if len(df) > 0:
            return df
        errors.append("fchart: 빈 응답")
    except Exception as e:  # noqa: BLE001
        errors.append(f"fchart: {e}")
    try:
        end = date.today()
        start = end - timedelta(days=int(days * 1.5))
        url = ("https://m.stock.naver.com/front-api/external/chart/domestic/info"
               f"?symbol={code}&requestType=1&startTime={start:%Y%m%d}"
               f"&endTime={end:%Y%m%d}&timeframe=day")
        res = requests.get(url, headers=HEADERS, timeout=10)
        res.raise_for_status()
        df = parse_front_api(res.text)
        if len(df) > 0:
            return df
        errors.append("front-api: 빈 응답")
    except Exception as e:  # noqa: BLE001
        errors.append(f"front-api: {e}")
    raise DataError("시세를 가져오지 못했습니다 → " + " | ".join(errors))


# ──────────────────────────────────────────────────────────────
# 기관·외국인 수급
# ──────────────────────────────────────────────────────────────
def parse_frgn_html(html: str) -> pd.DataFrame:
    """네이버 '외국인·기관 순매매 거래량' 표 → [date, inst, foreign]"""
    tables = pd.read_html(io.StringIO(html))
    for t in tables:
        if t.shape[1] < 7:
            continue
        flat = [" ".join(map(str, c)) if isinstance(c, tuple) else str(c) for c in t.columns]
        if not any("기관" in c for c in flat) or not any("외국인" in c for c in flat):
            continue
        t.columns = flat
        inst_col = next(c for c in flat if "기관" in c)
        frgn_col = next(c for c in flat if "외국인" in c and "순매매" in c) \
            if any("외국인" in c and "순매매" in c for c in flat) else next(c for c in flat if "외국인" in c)
        out = pd.DataFrame({
            "date": pd.to_datetime(t[flat[0]], format="%Y.%m.%d", errors="coerce"),
            "inst": t[inst_col].map(_num),
            "foreign": t[frgn_col].map(_num),
        }).dropna(subset=["date"])
        if not out.empty:
            return out
    return pd.DataFrame(columns=["date", "inst", "foreign"])


def _net_buy_mobile_api(code: str) -> pd.DataFrame:
    """네이버 모바일 증권 API: 일자별 기관·외국인 순매수 수량 (해외 서버에서도 동작)"""
    url = f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=20"
    res = requests.get(url, headers=HEADERS, timeout=10)
    res.raise_for_status()
    rows = res.json()
    return pd.DataFrame({
        "date": pd.to_datetime([r.get("bizdate") for r in rows], format="%Y%m%d", errors="coerce"),
        "inst": [_num(r.get("organPureBuyQuant")) for r in rows],
        "foreign": [_num(r.get("foreignerPureBuyQuant")) for r in rows],
    }).dropna(subset=["date"])


def _net_buy_frgn_page(code: str) -> pd.DataFrame:
    """네이버 금융 '외국인·기관 순매매' 페이지 (국내 접속에서만 예전 표 형식으로 나옴)"""
    frames = []
    for page in (1, 2):
        url = f"https://finance.naver.com/item/frgn.naver?code={code}&page={page}"
        res = requests.get(url, headers=HEADERS, timeout=10)
        res.encoding = "euc-kr"
        frames.append(parse_frgn_html(res.text))
        if sum(len(f) for f in frames) >= 20:
            break
        time.sleep(0.3)
    return pd.concat(frames)


def get_net_buy_20d(code: str) -> tuple[Optional[float], str]:
    """최근 20거래일 기관+외국인 순매수 주식수 합계"""
    errors = []
    for label, fetch in (("모바일 API", _net_buy_mobile_api), ("수급 페이지", _net_buy_frgn_page)):
        try:
            df = fetch(code).drop_duplicates("date").sort_values("date").tail(20)
            if len(df) >= 20:
                return float((df["inst"].fillna(0) + df["foreign"].fillna(0)).sum()), ""
            errors.append(f"{label}: {len(df)}일분만 확인됨")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{label}: {type(e).__name__}: {e}")
    return None, "수급 데이터 오류 → " + " | ".join(errors)


# ──────────────────────────────────────────────────────────────
# 네이버 증권 종목 지표 (PER·EPS·시가총액)
# ──────────────────────────────────────────────────────────────
def _won(text: Optional[str]) -> Optional[float]:
    """'1,087조 9,924억' → 원 단위 숫자"""
    if not text:
        return None
    total, found = 0.0, False
    for unit, mul in (("조", 1e12), ("억", 1e8)):
        m = re.search(r"([\d,]+)\s*" + unit, text)
        if m:
            total += float(m.group(1).replace(",", "")) * mul
            found = True
    return total if found else None


def get_naver_indicators(code: str) -> dict:
    """네이버 증권(모바일)이 보여주는 PER·EPS(최근 4분기 합산 기준)와 시가총액"""
    url = f"https://m.stock.naver.com/api/stock/{code}/integration"
    res = requests.get(url, headers={**HEADERS, "Referer": "https://m.stock.naver.com/"}, timeout=10)
    res.raise_for_status()
    infos = {t.get("code"): t for t in res.json().get("totalInfos", [])}

    def num(key):
        v = (infos.get(key) or {}).get("value") or ""
        m = re.search(r"-?[\d,]+(?:\.\d+)?", v)
        return _num(m.group(0)) if m else None  # 'N/A' 등은 None

    return {
        "per": num("per"),
        "eps": num("eps"),
        "per_date": ((infos.get("per") or {}).get("valueDesc") or "").rstrip("."),
        "market_cap": _won((infos.get("marketValue") or {}).get("value")),
    }


# ──────────────────────────────────────────────────────────────
# OpenDART
# ──────────────────────────────────────────────────────────────
def load_corp_list(api_key: str, force: bool = False) -> pd.DataFrame:
    """상장사 목록 [corp_code, corp_name, stock_code] (하루 한 번 갱신)"""
    path = CACHE_DIR / "corp_codes.csv"
    if path.exists() and not force and time.time() - path.stat().st_mtime < 86400:
        return pd.read_csv(path, dtype=str)
    res = requests.get(f"{DART}/corpCode.xml", params={"crtfc_key": api_key}, timeout=30)
    if not res.content.startswith(b"PK"):
        raise DataError(f"OpenDART 고유번호 파일 오류: {res.text[:200]}")
    with zipfile.ZipFile(io.BytesIO(res.content)) as z:
        root = ET.fromstring(z.read(z.namelist()[0]))
    rows = []
    for el in root.iter("list"):
        sc = (el.findtext("stock_code") or "").strip()
        if sc:
            rows.append({"corp_code": el.findtext("corp_code").strip(),
                         "corp_name": el.findtext("corp_name").strip(), "stock_code": sc})
    df = pd.DataFrame(rows).drop_duplicates("stock_code").sort_values("corp_name")
    df.to_csv(path, index=False)
    return df


REPORT_MONTHS = {"11013": 3, "11012": 6, "11014": 9, "11011": 12}
REPORT_NAME = {"11013": "1분기보고서", "11012": "반기보고서", "11014": "3분기보고서", "11011": "사업보고서"}


DART_CALLS = 0          # 이번 실행에서 OpenDART를 부른 횟수 (일일 한도 관리용)
DART_PACE_SEC = 0.0     # 호출 사이 쉬는 시간 (대량 수집 때만 사용)


import threading  # noqa: E402

_CALLS_LOCK = threading.Lock()


def _dart_get(api: str, params: dict) -> dict:
    global DART_CALLS
    for attempt in range(2):
        with _CALLS_LOCK:
            DART_CALLS += 1
        if DART_PACE_SEC:
            time.sleep(DART_PACE_SEC)
        try:
            res = requests.get(f"{DART}/{api}.json", params=params, timeout=(10, 60))
            res.raise_for_status()
            return res.json()
        except requests.RequestException:
            if attempt == 1:
                raise
            time.sleep(2)


def fetch_fs(api_key: str, corp_code: str, year: int, reprt: str,
             fs_order=("CFS", "OFS")) -> tuple[Optional[pd.DataFrame], str]:
    for fs in fs_order:
        j = _dart_get("fnlttSinglAcntAll", {"crtfc_key": api_key, "corp_code": corp_code,
                                            "bsns_year": str(year), "reprt_code": reprt, "fs_div": fs})
        st = j.get("status")
        if st == "000" and j.get("list"):
            return pd.DataFrame(j["list"]), fs
        if st in ("010", "011", "012", "020", "901"):
            raise DataError(f"OpenDART 오류 {st}: {j.get('message')}")
    return None, ""


def get_induty_code(api_key: str, corp_code: str) -> str:
    """기업개황의 업종코드(표준산업분류). 금융업 구분에 쓴다. 없으면 빈 문자열."""
    j = _dart_get("company", {"crtfc_key": api_key, "corp_code": corp_code})
    st = j.get("status")
    if st in ("010", "011", "012", "020", "901"):
        raise DataError(f"OpenDART 오류 {st}: {j.get('message')}")
    return str(j.get("induty_code") or "").strip()


NO_PERIODIC_MSG = "최근 1년여 동안 제출한 정기보고서가 없습니다(상장폐지·신규상장 등)."


def has_recent_periodic_report(api_key: str, corp_code: str) -> bool:
    """공시검색(작은 응답)으로 최근 정기보고서가 있는지 먼저 본다.
    상장폐지 회사에 재무제표를 여러 번 헛되이 요청하지 않기 위해서다."""
    j = _dart_get("list", {"crtfc_key": api_key, "corp_code": corp_code, "pblntf_ty": "A",
                           "bgn_de": (date.today() - timedelta(days=500)).strftime("%Y%m%d"),
                           "page_count": "1"})
    st = j.get("status")
    if st in ("010", "011", "012", "020", "901"):
        raise DataError(f"OpenDART 오류 {st}: {j.get('message')}")
    return st == "000" and int(j.get("total_count") or 0) > 0


def latest_report(api_key: str, corp_code: str):
    """가장 최근에 제출된 정기보고서를 찾는다."""
    if not has_recent_periodic_report(api_key, corp_code):
        raise DataError(NO_PERIODIC_MSG)
    y = date.today().year
    candidates = [(y, "11014"), (y, "11012"), (y, "11013"), (y - 1, "11011"),
                  (y - 1, "11014"), (y - 1, "11012"), (y - 1, "11013"), (y - 2, "11011")]
    for year, rc in candidates:
        df, fs = fetch_fs(api_key, corp_code, year, rc)
        if df is not None:
            return year, rc, df, fs
    raise DataError("최근 2년 안에 제출된 정기보고서 재무제표를 찾지 못했습니다.")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def find_amount(df: pd.DataFrame, sj: tuple, ids: tuple = (), names: tuple = (),
                contains: tuple = (), col: str = "thstrm_amount") -> Optional[float]:
    if df is None or col not in df.columns:
        return None
    sub = df[df["sj_div"].isin(sj)]
    for sjd in sj:  # sj 순서대로 우선
        part = sub[sub["sj_div"] == sjd]
        for i in ids:
            hit = part[part["account_id"] == i]
            if len(hit):
                v = _num(hit.iloc[0][col])
                if v is not None:
                    return v
        nm = part["account_nm"].map(_norm)
        for n in names:
            hit = part[nm == _norm(n)]
            if len(hit):
                v = _num(hit.iloc[0][col])
                if v is not None:
                    return v
        for c in contains:
            hit = part[nm.str.contains(_norm(c), regex=False)]
            if len(hit):
                v = _num(hit.iloc[0][col])
                if v is not None:
                    return v
    return None


IS = ("IS", "CIS")
BS = ("BS",)
ACC = {
    "revenue": dict(sj=IS, ids=("ifrs-full_Revenue",), names=("매출액", "수익(매출액)", "영업수익", "매출", "수익")),
    "gross": dict(sj=IS, ids=("ifrs-full_GrossProfit",), names=("매출총이익", "매출총이익(손실)", "매출총손익")),
    "op": dict(sj=IS, ids=("dart_OperatingIncomeLoss",), names=("영업이익", "영업이익(손실)", "영업손익", "영업손실")),
    "ni_owner": dict(sj=IS, ids=("ifrs-full_ProfitLossAttributableToOwnersOfParent",),
                     names=("지배기업의소유주에게귀속되는당기순이익", "지배기업소유주지분순이익",
                            "지배기업의소유주지분")),
    "ni": dict(sj=IS, ids=("ifrs-full_ProfitLoss",), names=("당기순이익", "당기순이익(손실)", "당기순손익")),
    "interest": dict(sj=IS, contains=("이자비용",)),
    "fin_cost": dict(sj=IS, ids=("ifrs-full_FinanceCosts",), names=("금융원가", "금융비용")),
    "liab": dict(sj=BS, ids=("ifrs-full_Liabilities",), names=("부채총계",)),
    "equity": dict(sj=BS, ids=("ifrs-full_Equity",), names=("자본총계",)),
    "owner_eq": dict(sj=BS, ids=("ifrs-full_EquityAttributableToOwnersOfParent",),
                     names=("지배기업의소유주에게귀속되는자본", "지배기업소유주지분")),
    "cap_stock": dict(sj=BS, ids=("ifrs-full_IssuedCapital",), names=("자본금",)),
    "cap_surplus": dict(sj=BS, names=("자본잉여금",), contains=("자본잉여금",)),
    "retained": dict(sj=BS, ids=("ifrs-full_RetainedEarnings",),
                     names=("이익잉여금", "이익잉여금(결손금)", "결손금", "미처분이익잉여금")),
    "cur_assets": dict(sj=BS, ids=("ifrs-full_CurrentAssets",), names=("유동자산",)),
    "cur_liab": dict(sj=BS, ids=("ifrs-full_CurrentLiabilities",), names=("유동부채",)),
}


def get(df, key, col="thstrm_amount"):
    if key == "revenue":
        return revenue_with_basis(df, col)[0]
    return find_amount(df, col=col, **ACC[key])


def revenue_with_basis(df, col="thstrm_amount") -> tuple[Optional[float], str]:
    """매출액. 금융회사처럼 '매출액' 줄이 없으면 업종별로 매출에 해당하는 줄을 대신 쓴다."""
    v = find_amount(df, col=col, **ACC["revenue"])
    if v is not None:
        return v, ""
    # 증권·은행: 순영업수익 합계 줄이 있는 경우
    v = find_amount(df, col=col, sj=IS, names=("순영업수익", "순영업손익", "총영업이익", "총영업수익"))
    if v is not None:
        return v, "금융업: 순영업수익(총영업이익) 기준"
    # 은행지주: 합계 줄 없이 순이자이익·순수수료이익으로 나눠 공시
    ni = find_amount(df, col=col, sj=IS, names=("순이자이익", "순이자손익", "이자손익"))
    nf = find_amount(df, col=col, sj=IS, names=("순수수료이익", "순수수료손익", "순수수료수익(비용)", "수수료손익"))
    if ni is not None and nf is not None:
        return ni + nf, "금융업: 순이자이익+순수수료이익 기준"
    # 보험
    v = find_amount(df, col=col, sj=IS, names=("보험영업수익", "보험수익", "보험서비스수익"))
    if v is not None:
        return v, "보험업: 보험수익 기준"
    return None, ""


def flow(df, key, is_annual: bool) -> Optional[float]:
    """손익 항목: 분기·반기는 누적금액, 사업보고서는 당기금액"""
    if is_annual:
        return get(df, key)
    v = get(df, key, "thstrm_add_amount")
    return v if v is not None else get(df, key)


def _shares_from_row(r: dict) -> Optional[float]:
    """발행주식 총수. 회사마다 채운 칸이 달라 여러 칸을 차례로 본다."""
    v = _num(r.get("istc_totqy"))  # 발행주식의 총수(Ⅱ-Ⅲ)
    if v:
        return v
    issued, retired = _num(r.get("now_to_isu_stock_totqy")), _num(r.get("now_to_dcrs_stock_totqy"))
    if issued:  # 현재까지 발행한 주식 총수 - 감소한 주식 총수
        return issued - (retired or 0)
    flo, tre = _num(r.get("distb_stock_co")), _num(r.get("tesstk_co"))
    if flo:  # 유통주식수 + 자기주식수
        return flo + (tre or 0)
    return None


def get_shares_status(api_key: str, corp_code: str, year: int, reprt: str) -> tuple[Optional[float], str]:
    """발행주식수(보통주)와, 못 찾았을 때 그 이유(OpenDART 응답 상태)"""
    st, msg = "", ""
    for attempt in range(3):  # 일시적인 응답 오류는 잠시 쉬고 다시 묻는다
        j = _dart_get("stockTotqySttus", {"crtfc_key": api_key, "corp_code": corp_code,
                                          "bsns_year": str(year), "reprt_code": reprt})
        st, msg = j.get("status"), j.get("message")
        if st == "000":
            rows = j.get("list", [])
            for key in ("보통", "합계"):
                for r in rows:
                    if key in (r.get("se") or ""):
                        v = _shares_from_row(r)
                        if v:
                            return v, st
            # 어느 칸에도 값이 없을 때: 다음에 원인을 볼 수 있게 행 이름과 값을 남긴다
            brief = "; ".join(f"{r.get('se')}:{r.get('istc_totqy')}/{r.get('now_to_isu_stock_totqy')}"
                              f"/{r.get('distb_stock_co')}" for r in rows[:4])
            return None, f"000(보통주 행 없음) [{brief}]"
        if st in ("010", "011", "012", "020", "901"):
            raise DataError(f"OpenDART 오류 {st}: {msg}")
        if st == "013":
            return None, f"013 {msg}"
        time.sleep(1 + attempt)
    return None, f"{st} {msg}"


def get_shares(api_key: str, corp_code: str, year: int, reprt: str) -> Optional[float]:
    return get_shares_status(api_key, corp_code, year, reprt)[0]


RAW_FIELDS = ("report_label", "months", "revenue_ann", "revenue_prev", "op_income_ann",
              "op_income_prev", "net_income_owner_ann", "interest_expense_ann", "interest_label",
              "total_liabilities", "total_equity", "owner_equity", "capital_stock",
              "capital_surplus", "retained_earnings")


def fetch_fundamentals_raw(api_key: str, corp_code: str) -> dict:
    """주가와 무관한 재무 값만 모은다 (JSON으로 저장할 수 있는 형태)."""
    warns = []
    year, rc, cur, fs = latest_report(api_key, corp_code)
    months = REPORT_MONTHS[rc]
    is_annual = rc == "11011"
    k = 12 / months

    def ann(key):
        v = flow(cur, key, is_annual)
        return None if v is None else v * k

    # 직전 사업연도 사업보고서 (손실 이력·성장률 비교용)
    if is_annual:
        ann_df, base_year, ann_fs = cur, year, fs
    else:
        ann_df, ann_fs = fetch_fs(api_key, corp_code, year - 1, "11011", (fs, "CFS", "OFS"))
        base_year = year - 1
        if ann_df is None:
            warns.append(f"{year - 1}년 사업보고서를 찾지 못해 성장률·손실이력 일부를 계산하지 못했습니다.")

    if is_annual:
        rev_prev, op_prev = get(cur, "revenue", "frmtrm_amount"), get(cur, "op", "frmtrm_amount")
    else:
        rev_prev, op_prev = get(ann_df, "revenue"), get(ann_df, "op")

    # 단기 성장률: 같은 기간끼리 비교 (분기·반기는 올해 누적 vs 작년 같은 기간 누적)
    def prev_cum(key):
        v = get(cur, key, "frmtrm_add_amount")
        if v is None and months == 3:  # 1분기 보고서는 누적 칸이 없을 수 있음
            v = get(cur, key, "frmtrm_q_amount")
            if v is None:
                v = get(cur, key, "frmtrm_amount")
        return v

    if is_annual:
        short = {"basis": "직전 사업연도 대비",
                 "rev": get(cur, "revenue"), "rev_prev": get(cur, "revenue", "frmtrm_amount"),
                 "op": get(cur, "op"), "op_prev": get(cur, "op", "frmtrm_amount")}
    else:
        short = {"basis": f"작년 같은 기간({months}개월 누적) 대비",
                 "rev": flow(cur, "revenue", False), "rev_prev": prev_cum("revenue"),
                 "op": flow(cur, "op", False), "op_prev": prev_cum("op")}

    # 최근 사업연도 실적 (3년 연평균 성장률용): 연도 → [매출, 영업이익]
    hist = {}
    if ann_df is not None:
        for col, yr in (("thstrm_amount", base_year), ("frmtrm_amount", base_year - 1),
                        ("bfefrmtrm_amount", base_year - 2)):
            hist[str(yr)] = [get(ann_df, "revenue", col), get(ann_df, "op", col)]
        old, _ = fetch_fs(api_key, corp_code, base_year - 1, "11011", (ann_fs, "CFS", "OFS"))
        if old is not None:  # 1년 전 사업보고서의 전전기 = 3년 전
            hist[str(base_year - 3)] = [get(old, "revenue", "bfefrmtrm_amount"),
                                        get(old, "op", "bfefrmtrm_amount")]

    loss_hist = []
    if ann_df is not None:
        for col, yr in (("thstrm_amount", base_year), ("frmtrm_amount", base_year - 1),
                        ("bfefrmtrm_amount", base_year - 2)):
            op = get(ann_df, "op", col)
            gp = get(ann_df, "gross", col)
            if op is not None or gp is not None:
                loss_hist.append([yr, op, gp])

    ni_owner = ann("ni_owner")
    if ni_owner is None:
        ni_owner = ann("ni")

    interest, label = ann("interest"), "이자비용 기준"
    if interest is None:
        interest, label = ann("fin_cost"), "이자비용 항목이 없어 금융원가로 대체(이자 외 비용 포함)"
    if interest is not None:
        interest = abs(interest)

    owner_eq = get(cur, "owner_eq")
    if owner_eq is None:
        owner_eq = get(cur, "equity")

    rev_now, revenue_basis = revenue_with_basis(cur, "thstrm_add_amount" if not is_annual else "thstrm_amount")
    if rev_now is None:
        rev_now, revenue_basis = revenue_with_basis(cur)
    if rev_now is None:
        warns.append("매출액 항목이 없습니다. 금융업 등 재무제표 양식이 다른 업종은 일부 기준이 맞지 않을 수 있습니다.")

    return {
        "report_label": f"{year}년 {REPORT_NAME[rc]} ({'연결' if fs == 'CFS' else '별도'})",
        "months": months,
        "revenue_ann": ann("revenue"), "revenue_prev": rev_prev,
        "op_income_ann": ann("op"), "op_income_prev": op_prev,
        "net_income_owner_ann": ni_owner,
        "interest_expense_ann": interest, "interest_label": label,
        "total_liabilities": get(cur, "liab"), "total_equity": get(cur, "equity"),
        "owner_equity": owner_eq, "capital_stock": get(cur, "cap_stock"),
        "capital_surplus": get(cur, "cap_surplus"), "retained_earnings": get(cur, "retained"),
        "current_assets": get(cur, "cur_assets"), "current_liabilities": get(cur, "cur_liab"),
        "loss_history": loss_hist,
        "short": short,
        "hist": hist,
        "revenue_basis": revenue_basis,
        **_shares_fields(api_key, corp_code, year, rc),
        "warns": warns,
    }


def _shares_fields(api_key: str, corp_code: str, year: int, rc: str) -> dict:
    """발행주식수. 분기보고서에는 주식 총수 표가 비어 있는 회사가 많아,
    없으면 반기보고서 → 직전 사업보고서 순으로 찾는다."""
    tries = [(year, rc)]
    if rc in ("11013", "11014"):
        tries.append((year, "11012"))
    if rc != "11011":
        tries.append((year - 1, "11011"))
    first_st = ""
    for y, r in tries:
        shares, st = get_shares_status(api_key, corp_code, y, r)
        if shares:
            out = {"shares": shares}
            if (y, r) != (year, rc):
                out["shares_source"] = f"{y}년 {REPORT_NAME[r]}"
            return out
        first_st = first_st or st
    return {"shares": None, "shares_status": first_st}


def report_of(label: str) -> Optional[tuple[int, str]]:
    """'2026년 3분기보고서 (연결)' → (2026, '11014')"""
    m = re.match(r"(\d{4})년 (\S+)", label or "")
    if not m:
        return None
    rc = next((k for k, v in REPORT_NAME.items() if v == m.group(2)), None)
    return (int(m.group(1)), rc) if rc else None


def fundamentals_from_raw(raw: dict, close_price: float) -> tuple[Fundamentals, list]:
    """저장된 재무 값 + 현재가 → 점수 계산용 Fundamentals"""
    warns = list(raw.get("warns", []))
    shares = raw.get("shares")
    if not shares:
        warns.append("발행주식수를 찾지 못해 PER·수급 강도를 계산하지 못했습니다.")
    f = Fundamentals(
        **{k: raw.get(k) for k in RAW_FIELDS},
        market_cap=close_price * shares if shares else None,
        loss_history=[tuple(x) for x in raw.get("loss_history", [])],
    )
    f.shares = shares  # 수급 강도 계산용
    f.short = raw.get("short")  # 단기 성장률용 (예전 수집분엔 없음)
    f.hist = raw.get("hist")    # 3년 연평균 성장률용
    f.current_assets = raw.get("current_assets")       # 유동비율용
    f.revenue_basis = raw.get("revenue_basis", "")     # 금융회사의 매출 대용 기준
    f.induty_code = raw.get("induty_code")             # 업종코드 (금융업 구분용)
    f.corp_name = raw.get("corp_name", "")
    f.current_liabilities = raw.get("current_liabilities")
    return f, warns


def get_fundamentals(api_key: str, corp_code: str, close_price: float) -> tuple[Fundamentals, list]:
    return fundamentals_from_raw(fetch_fundamentals_raw(api_key, corp_code), close_price)


# ──────────────────────────────────────────────────────────────
# 미리 받아 둔 DART 데이터 (GitHub Actions가 매일 갱신 → data/ 폴더)
# Streamlit Cloud 서버에서는 OpenDART 접속이 막혀 있어 이 파일을 읽는다.
# ──────────────────────────────────────────────────────────────
DATA_DIR = Path(__file__).parent / "data"
CORP_FILE = DATA_DIR / "corp_codes.csv"
FUND_FILE = DATA_DIR / "fundamentals.json"


def cache_available() -> bool:
    return CORP_FILE.exists() and FUND_FILE.exists()


def load_cached_corp_list() -> Optional[pd.DataFrame]:
    return pd.read_csv(CORP_FILE, dtype=str) if CORP_FILE.exists() else None


def load_cached_fundamentals() -> Optional[dict]:
    import json
    if not FUND_FILE.exists():
        return None
    return json.loads(FUND_FILE.read_text(encoding="utf-8"))
