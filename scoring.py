"""
점수 계산 로직 (데이터 수집과 분리된 순수 계산부)

기술적 분석 70점 = ① 저점권 30점 + ② 추세전환 40점 + ③ 하락징후 감점(-5)  → 0~70점으로 보정
기본적 분석 30점 = PER 4 + ROE 3 + 유동비율 1 + 유보율 2 + 단기·3년 성장 12 + 부채비율 3(~-5)
                  + 이자보상배율 5 + 손실 감점(최대 -10)                    → 0~30점으로 보정
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pandas as pd


@dataclass
class Item:
    group: str          # 구분
    name: str           # 항목명
    value: str          # 측정값(표시용)
    score: float        # 받은 점수
    max_score: str      # 배점(표시용)
    rule: str           # 기준 설명
    note: str = ""      # 데이터 부족 등 참고


@dataclass
class ScoreResult:
    items: list = field(default_factory=list)
    raw_total: float = 0.0
    total: float = 0.0
    warnings: list = field(default_factory=list)

    def add(self, item: Item):
        self.items.append(item)

    def to_frame(self) -> pd.DataFrame:
        return pd.DataFrame([{
            "구분": i.group, "항목": i.name, "측정값": i.value,
            "점수": i.score, "배점": i.max_score, "기준": i.rule, "참고": i.note,
        } for i in self.items])


def _pct(x: Optional[float], digits: int = 1) -> str:
    return "-" if x is None or pd.isna(x) else f"{x:.{digits}f}%"


# ──────────────────────────────────────────────────────────────
# 기술적 분석
# ──────────────────────────────────────────────────────────────
def add_indicators(px: pd.DataFrame) -> pd.DataFrame:
    """px: index=날짜, columns=[open, high, low, close, volume]"""
    df = px.copy()
    for n in (5, 20, 60, 120, 240):
        df[f"ma{n}"] = df["close"].rolling(n).mean()
    ema12 = df["close"].ewm(span=12, adjust=False).mean()
    ema26 = df["close"].ewm(span=26, adjust=False).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9, adjust=False).mean()
    df["macd_hist"] = df["macd"] - df["macd_signal"]
    return df


def _crossed_up_within(a: pd.Series, b: pd.Series, days: int) -> bool:
    """최근 days 거래일 안에 a가 b를 아래에서 위로 뚫은 적이 있는가"""
    diff = (a - b).dropna()
    if len(diff) < days + 1:
        return False
    recent = diff.iloc[-(days + 1):]
    prev, cur = recent.shift(1).iloc[1:], recent.iloc[1:]
    return bool(((prev <= 0) & (cur > 0)).any())


def technical_score(px: pd.DataFrame, net_buy_shares_20d: Optional[float],
                    shares_outstanding: Optional[float]) -> ScoreResult:
    r = ScoreResult()
    df = add_indicators(px)
    last = df.iloc[-1]
    close = float(last["close"])

    if len(df) < 260:
        r.warnings.append(f"시세 데이터가 {len(df)}거래일뿐이라 일부 항목(240일선·52주)이 정확하지 않을 수 있습니다.")

    # ① 저점권 (하락률 12 + 범위 내 위치 8 + 이격도 10 = 30점) ------
    G1 = "① 저점권"
    win3y = df.tail(735)  # 약 3년(연 245거래일)
    high3y = float(win3y["high"].max())
    low3y = float(win3y["low"].min())
    note3y = "" if len(df) >= 700 else f"데이터 {len(df)}일 기준(3년 미만)"

    drop = (1 - close / high3y) * 100
    s = 12 if drop > 50 else 8 if drop >= 30 else 4 if drop >= 15 else 0
    r.add(Item(G1, "3년 최고가 대비 하락률", _pct(drop), s, "12",
               "50% 초과 12 / 30~50% 8 / 15~30% 4 / 15% 미만 0", note3y))

    rule_pos = "하위 0~25% 8 / 25~40% 6 / 40~60% 3 / 60% 초과 0"
    if high3y > low3y:
        pos = (close - low3y) / (high3y - low3y) * 100
        s = 8 if pos < 25 else 6 if pos < 40 else 3 if pos <= 60 else 0
        r.add(Item(G1, "3년 가격 범위 내 위치", f"하위 {pos:.1f}%", s, "8", rule_pos,
                   f"3년 최저 {low3y:,.0f} ~ 최고 {high3y:,.0f}" + (f" · {note3y}" if note3y else "")))
    else:
        r.add(Item(G1, "3년 가격 범위 내 위치", "-", 0, "8", rule_pos, "가격 범위 계산 불가"))

    ma240 = last["ma240"]
    rule_disp = "75~80 10 / 80~90 8 / 90~100 5 / 100~110 2 / 110 초과 0 / 75 미만 0"
    if pd.isna(ma240):
        r.add(Item(G1, "240일 이격도", "-", 0, "10", rule_disp, "상장 후 240거래일 미만"))
    else:
        disp = close / ma240 * 100
        if 75 <= disp < 80:
            s = 10
        elif 80 <= disp < 90:
            s = 8
        elif 90 <= disp < 100:
            s = 5
        elif 100 <= disp <= 110:
            s = 2
        else:  # 75 미만(급락 중일 가능성) 또는 110 초과
            s = 0
        r.add(Item(G1, "240일 이격도", f"{disp:.1f}", s, "10", rule_disp))

    # ② 추세전환 ----------------------------------------------
    G2 = "② 추세전환"
    golden = _crossed_up_within(df["macd"], df["macd_signal"], 20)
    above = bool(last["macd"] > last["macd_signal"])
    s1 = 10 if (golden and above) else 0
    s2 = 5 if last["macd"] > 0 else 0
    r.add(Item(G2, "MACD 상승전환",
               f"골든크로스 {'O' if golden else 'X'}, 현재 시그널 {'위' if above else '아래'}, "
               f"MACD {last['macd']:.1f}", s1 + s2, "15",
               "20일 내 시그널선 상향돌파 후 유지 10 + MACD 0선 위 5"))

    ma20_now, ma20_5 = df["ma20"].iloc[-1], df["ma20"].iloc[-6]
    up = bool(ma20_now > ma20_5)
    r.add(Item(G2, "20일선 상승 전환", f"{ma20_5:,.0f} → {ma20_now:,.0f}",
               5 if up else 0, "5", "20일선 오늘 값 > 5일 전 값이면 5"))

    crossed = _crossed_up_within(df["ma20"], df["ma60"], 20) and last["ma20"] > last["ma60"]
    if crossed:
        s, v = 10, "20일선이 60일선 상향 돌파"
    elif last["ma20"] < last["ma60"]:
        gap_now = last["ma60"] - last["ma20"]
        gap_prev = df["ma60"].iloc[-6] - df["ma20"].iloc[-6]
        s = 5 if gap_now < gap_prev else 0
        v = f"20일선이 아래 (간격 {'좁혀지는 중' if s else '벌어지는 중'})"
    else:
        s, v = 0, "20일선이 위 (돌파 20일 경과)"
    r.add(Item(G2, "이동평균선 교차", v, s, "10",
               "20일 내 20일선>60일선 돌파 10 / 아래지만 간격 축소 5"))

    last20_low = float(df["low"].tail(20).min())
    prior = df["low"].iloc[-250:-20] if len(df) > 20 else df["low"]
    prior_low = float(prior.min()) if len(prior) else last20_low
    ok = last20_low >= prior_low
    r.add(Item(G2, "바닥 확인", f"최근20일 저가 {last20_low:,.0f} / 이전 52주 저가 {prior_low:,.0f}",
               5 if ok else 0, "5", "최근 20일 동안 52주 최저가를 새로 쓰지 않았으면 5"))

    if net_buy_shares_20d is None or not shares_outstanding:
        r.add(Item(G2, "기관·외국인 매수 강도", "-", 0, "5",
                   "순매수 ÷ 발행주식수: 0.5%↑ 5 / 0~0.5% 3 / 마이너스 0", "수급 데이터 없음"))
    else:
        ratio = net_buy_shares_20d / shares_outstanding * 100
        s = 5 if ratio >= 0.5 else (3 if ratio > 0 else 0)
        r.add(Item(G2, "기관·외국인 매수 강도", _pct(ratio, 2), s, "5",
                   "20일 순매수 ÷ 발행주식수(=순매수액÷시총): 0.5%↑ 5 / 0~0.5% 3 / 마이너스 0"))

    # ③ 하락징후 감점 -----------------------------------------
    G3 = "③ 하락징후"
    ret = df["close"].pct_change() * 100
    avg_vol_prev20 = df["volume"].shift(1).rolling(20).mean()
    cond = (df["volume"] >= 3 * avg_vol_prev20) & (ret <= -10)
    hits = cond.tail(20)
    hit_dates = [d.strftime("%Y-%m-%d") for d in hits[hits].index]
    r.add(Item(G3, "대량 거래 급락", ", ".join(hit_dates) if hit_dates else "없음",
               -5 if hit_dates else 0, "-5",
               "20일 내 거래량 ≥ 직전20일 평균×3 이면서 -10% 이상 하락한 날 있으면 -5"))

    # 합계 ------------------------------------------------------
    trend = sum(i.score for i in r.items if i.group == G2)
    if trend < 20:
        r.warnings.append(f"추세전환 미확인: ② 추세전환 점수가 {trend:.0f}/40점으로 20점 미만입니다.")
    r.raw_total = sum(i.score for i in r.items)
    r.total = float(min(max(r.raw_total, 0), 70))
    return r


# ──────────────────────────────────────────────────────────────
# 기본적 분석
# ──────────────────────────────────────────────────────────────
@dataclass
class Fundamentals:
    """
    *_ann: 연환산 값(분기 중이면 누적×12/개월, 사업보고서면 연간값)
    *_prev: 직전 사업연도 연간값
    loss_history: 최근 3개 사업연도 [(연도, 영업이익, 매출총이익 or None), ...]
    """
    report_label: str
    months: int
    revenue_ann: Optional[float]
    revenue_prev: Optional[float]
    op_income_ann: Optional[float]
    op_income_prev: Optional[float]
    net_income_owner_ann: Optional[float]
    interest_expense_ann: Optional[float]
    interest_label: str
    total_liabilities: Optional[float]
    total_equity: Optional[float]
    owner_equity: Optional[float]
    capital_stock: Optional[float]
    capital_surplus: Optional[float]
    retained_earnings: Optional[float]
    market_cap: Optional[float]
    loss_history: list


def _growth(cur, prev):
    if cur is None or prev is None or prev == 0:
        return None
    return (cur / prev - 1) * 100


# ── 금융업 구분: 기업개황 업종코드(한국표준산업분류) + 재무제표 양식 ──────────
FIN_DEBT_RULES = {  # (3점 미만, 0점 이하, -2점 이하) 경계, 그 위는 -5
    "은행": (1200, 1500, 1700),
    "증권": (700, 900, 1000),
    "보험": (400, 700, 900),
    "카드·캐피탈": (400, 600, 700),
}


def financial_sector(f) -> Optional[str]:
    """금융회사면 '은행'·'증권'·'보험'·'카드·캐피탈' 중 하나, 아니면 None"""
    code = str(getattr(f, "induty_code", "") or "")
    basis = str(getattr(f, "revenue_basis", "") or "")
    name = str(getattr(f, "corp_name", "") or "")
    fin_stmt = basis.startswith("금융업") or basis.startswith("보험업")  # 매출액 대신 이자이익·보험수익을 쓰는 양식

    def by_statement(default="은행"):
        if basis.startswith("보험업"):
            return "보험"
        if "증권" in name:
            return "증권"
        if "카드" in name or "캐피탈" in name:
            return "카드·캐피탈"
        return default

    if code.startswith("641"):
        return "은행"
    if code.startswith("65"):
        return "보험"
    if code.startswith("6612"):
        return "증권"
    if code[:5] in ("64911", "64912", "64913"):  # 리스·캐피탈, 신용카드, 할부금융
        return "카드·캐피탈"
    if code.startswith("64992"):  # 지주회사: 금융지주만 (LG·SK 같은 일반 지주는 제외)
        return by_statement() if (fin_stmt or "금융" in name) else None
    if code.startswith("64"):  # 창투·신탁·리츠·스팩·일반 지주(649) 등: 금융업 양식 재무제표일 때만
        return by_statement("카드·캐피탈") if fin_stmt else None
    if not code and fin_stmt:  # 업종코드를 아직 못 받은 종목
        return by_statement()
    return None


def fundamental_score(f: Fundamentals) -> ScoreResult:
    r = ScoreResult()
    G = "기본적 분석"
    ann_note = "" if f.months == 12 else f"{f.months}개월 누적 연환산"
    sector = financial_sector(f)
    r.sector = sector

    if sector:
        # 금융업: ROE를 반영한 PBR 할인율 (7점) — 적정 PBR = ROE ÷ 10%(자기자본비용 가정)
        roe = None
        if f.net_income_owner_ann is not None and f.owner_equity and f.owner_equity > 0:
            roe = f.net_income_owner_ann / f.owner_equity * 100
        pbr_rule = "PBR ÷ (ROE÷10%): 0.6 미만 7 / 0.6~0.8 5 / 0.8~1.0 2 / 1.0 초과 0"
        if roe is None or not f.market_cap:
            r.add(Item(G, "PBR 할인율", "-", 0, "7", pbr_rule, "시가총액 또는 자본·순이익 확인 불가"))
        else:
            pbr = f.market_cap / f.owner_equity
            if roe <= 0:
                r.add(Item(G, "PBR 할인율", f"PBR {pbr:.2f}배 · ROE 마이너스", 0, "7", pbr_rule, ann_note))
            else:
                ratio = pbr / (roe / 10)
                sc = 7 if ratio < 0.6 else 5 if ratio < 0.8 else 2 if ratio <= 1.0 else 0
                r.add(Item(G, "PBR 할인율", f"{ratio:.2f} (PBR {pbr:.2f}배 · 적정 {roe / 10:.2f}배)", sc, "7",
                           pbr_rule, ann_note))
        roe_rule = "12% 이상 6 / 10~12% 4 / 8~10% 2 / 8% 미만 0"
        if roe is None:
            r.add(Item(G, "ROE", "-", 0, "6", roe_rule, "자본 또는 순이익 확인 불가"))
        else:
            sc = 6 if roe >= 12 else 4 if roe >= 10 else 2 if roe >= 8 else 0
            r.add(Item(G, "ROE", _pct(roe), sc, "6", roe_rule, ann_note))
    else:
        # PER (4점): 네이버 증권 PER(최근 4분기 EPS 기준)을 먼저 쓰고, 없으면 직접 계산
        per_rule = "0~5배 4 / 5~10배 3 / 10~15배 2 / 15~20배 1 / 20배 초과 0"

        def per_pts(p):
            return 4 if p < 5 else 3 if p < 10 else 2 if p < 15 else 1 if p <= 20 else 0

        per_n, eps_n = getattr(f, "per_naver", None), getattr(f, "eps_naver", None)
        per_date = getattr(f, "per_naver_date", "")
        per_src = "네이버 증권, 최근 4분기 실적" + (f" ({per_date} 기준)" if per_date else "")
        if eps_n is not None and eps_n <= 0:
            r.add(Item(G, "PER", "적자", 0, "4", per_rule, per_src))
        elif per_n is not None and per_n > 0:
            r.add(Item(G, "PER", f"{per_n:.2f}배", per_pts(per_n), "4", per_rule, per_src))
        elif f.market_cap and f.net_income_owner_ann is not None:
            if f.net_income_owner_ann <= 0:
                r.add(Item(G, "PER", "적자", 0, "4", per_rule, ann_note))
            else:
                per = f.market_cap / f.net_income_owner_ann
                r.add(Item(G, "PER", f"{per:.1f}배", per_pts(per), "4", per_rule, ann_note))
        else:
            r.add(Item(G, "PER", "-", 0, "4", per_rule, "시가총액 또는 순이익 확인 불가"))

        # ROE (3점)
        roe_rule = "10% 이상 3 / 6~10% 2 / 4~6% 1 / 그 외 0"
        if f.net_income_owner_ann is not None and f.owner_equity and f.owner_equity > 0:
            roe = f.net_income_owner_ann / f.owner_equity * 100
            sc = 3 if roe >= 10 else 2 if roe >= 6 else 1 if roe >= 4 else 0
            r.add(Item(G, "ROE", _pct(roe), sc, "3", roe_rule, ann_note))
        else:
            r.add(Item(G, "ROE", "-", 0, "3", roe_rule, "자본 또는 순이익 확인 불가"))

    # 유동비율 (1점) — 금융업은 유동·비유동 구분이 없어 제외
    ca, cl = getattr(f, "current_assets", None), getattr(f, "current_liabilities", None)
    if sector:
        r.add(Item(G, "유동비율", "해당 없음", 0, "-", "", f"금융업({sector})은 평가하지 않음"))
    elif getattr(f, "short", None) is None and ca is None:
        r.add(Item(G, "유동비율", "-", 0, "1", "100% 이상 1", "다음 데이터 갱신 때 계산됩니다"))
    elif ca is None or not cl or cl <= 0:
        r.add(Item(G, "유동비율", "-", 0, "1", "100% 이상 1",
                   "유동자산·유동부채 구분이 없음(금융업 등)"))
    else:
        cr = ca / cl * 100
        r.add(Item(G, "유동비율", _pct(cr, 0), 1 if cr >= 100 else 0, "1", "100% 이상 1"))

    # 유보율
    if f.capital_stock and f.capital_stock > 0 and f.retained_earnings is not None:
        reserve = ((f.capital_surplus or 0) + f.retained_earnings) / f.capital_stock * 100
        note = "" if f.capital_surplus is not None else "자본잉여금 항목 없음(0 처리)"
        r.add(Item(G, "유보율", f"{reserve:,.0f}%", 2 if reserve > 500 else 0, "2",
                   "(자본잉여금+이익잉여금)÷자본금 500% 초과 2", note))
    else:
        r.add(Item(G, "유보율", "-", 0, "2", "", "자본금·잉여금 확인 불가"))

    # ── 성장성: 단기 성장률(매출 3·영업이익 3) + 3년 연평균 성장률(매출 3·영업이익 3)
    def tier(g, hi, mid):
        return 3 if g >= hi else 2 if g >= mid else 1 if g >= 0 else 0

    short = getattr(f, "short", None)
    if short:
        basis = short.get("basis", "")
        s_rev, s_rev_prev, s_op, s_op_prev = short.get("rev"), short.get("rev_prev"), short.get("op"), short.get("op_prev")
    else:  # 예전 방식으로 수집된 데이터
        basis = f"직전 사업연도 대비{(' · ' + ann_note) if ann_note else ''} (다음 데이터 갱신 때 같은 기간 비교로 바뀜)"
        s_rev, s_rev_prev, s_op, s_op_prev = f.revenue_ann, f.revenue_prev, f.op_income_ann, f.op_income_prev

    rule_rev = "증가율 10%↑ 3 / 5~10% 2 / 0~5% 1 / 감소 0"
    g = _growth(s_rev, s_rev_prev)
    if g is None:
        r.add(Item(G, "단기 성장: 매출", "-", 0, "3", rule_rev, "매출 확인 불가"))
    else:
        rb = getattr(f, "revenue_basis", "")
        r.add(Item(G, "단기 성장: 매출", _pct(g), tier(g, 10, 5), "3", rule_rev,
                   basis + (f" · {rb}" if rb else "")))

    rule_op = "증가율 20%↑ 3 / 10~20% 2 / 0~10% 1 / 감소 0 / 흑자전환 2 / 적자축소 1"
    if s_op is None or s_op_prev is None:
        r.add(Item(G, "단기 성장: 영업이익", "-", 0, "3", rule_op, "영업이익 확인 불가"))
    else:
        if s_op_prev <= 0 < s_op:
            sc, v = 2, "흑자 전환"
        elif s_op_prev < 0 and s_op < 0:
            sc, v = (1, "적자 축소") if s_op > s_op_prev else (0, "적자 확대")
        elif s_op_prev > 0 and s_op <= 0:
            sc, v = 0, "적자 전환"
        else:
            g = _growth(s_op, s_op_prev)
            sc, v = tier(g, 20, 10), _pct(g)
        r.add(Item(G, "단기 성장: 영업이익", v, sc, "3", rule_op, basis))

    hist = getattr(f, "hist", None) or {}
    short_vals = {0: (s_rev, s_rev_prev), 1: (s_op, s_op_prev)}
    for idx, label, hi, mid in ((0, "매출", 10, 5), (1, "영업이익", 20, 10)):
        name = f"3년 연평균: {label}"
        rule = (f"연평균 {hi}%↑ 3 / {mid}~{hi}% 2 / 0~{mid}% 1 / 감소 0"
                + (" / 매년 적자 축소 1 (그 밖에 적자 포함 0)" if idx else "")
                + f" · 과거 실적이 없으면 단기 성장률을 2배 기준({hi * 2}%↑ 3 / {mid * 2}~{hi * 2}% 2 / 0~{mid * 2}% 1)으로 평가")
        years = sorted(int(y) for y, v in hist.items() if v and v[idx] is not None)
        end = years[-1] if years else None
        start = None if end is None else end - 3 if end - 3 in years else end - 2 if end - 2 in years else None
        if start is None:
            # 비교할 과거 실적이 없으면 단기 성장률로 대신 평가하되 기준을 2배로 엄격하게
            cur, prev = short_vals[idx]
            why = "다음 데이터 갱신 전이라" if not hist else "비교할 과거 사업연도 실적이 없어"
            fb_note = f"{why} 단기 성장률을 2배 기준으로 대신 평가"
            if cur is None or prev is None:
                r.add(Item(G, name, "-", 0, "3", rule, f"{why} 단기 성장률로 대신하려 했으나 {label} 확인 불가"))
            elif prev <= 0 or cur <= 0:
                r.add(Item(G, name, "단기 적자 포함", 0, "3", rule, fb_note + " (적자가 끼면 0)"))
            else:
                g = _growth(cur, prev)
                r.add(Item(G, name, f"단기 {_pct(g)}", tier(g, hi * 2, mid * 2), "3", rule, fb_note))
            continue
        n = end - start
        v0, v1 = hist[str(start)][idx], hist[str(end)][idx]
        note = f"{start}→{end} 사업연도" + ("" if n == 3 else " (3년 전 실적이 없어 2년 기준)")
        if idx == 0 and getattr(f, "revenue_basis", ""):
            note += f" · {f.revenue_basis}"
        if v0 <= 0 or v1 <= 0:
            # 영업이익: 기간 내 매년 적자이면서 적자 폭이 해마다 줄었으면 1점
            seq = [hist.get(str(y)) for y in range(start, end + 1)]
            vals = [s[idx] if s and s[idx] is not None else None for s in seq]
            shrinking = (idx == 1 and None not in vals and all(v < 0 for v in vals)
                         and all(b > a for a, b in zip(vals, vals[1:])))
            if shrinking:
                r.add(Item(G, name, "적자 매년 축소", 1, "3", rule, note))
            else:
                r.add(Item(G, name, "계산 불가(적자 포함)", 0, "3", rule, note))
        else:
            cagr = ((v1 / v0) ** (1 / n) - 1) * 100
            r.add(Item(G, name, _pct(cagr), tier(cagr, hi, mid), "3", rule, note))

    # 부채비율
    rule_d = "100% 미만 3 / 100~200% 0 / 200~250% -2 / 250% 초과 -5"
    cut = (100, 200, 250)
    if sector:
        cut = FIN_DEBT_RULES[sector]
        rule_d = (f"{sector}: {cut[0]:,}% 미만 3 / {cut[0]:,}~{cut[1]:,}% 0 / "
                  f"{cut[1]:,}~{cut[2]:,}% -2 / {cut[2]:,}% 초과 -5")
    if f.total_liabilities is None or f.total_equity is None:
        r.add(Item(G, "부채비율", "-", 0, "3 ~ -5", rule_d, "확인 불가"))
    elif f.total_equity <= 0:
        r.add(Item(G, "부채비율", "자본잠식", -5, "3 ~ -5", rule_d))
    else:
        d = f.total_liabilities / f.total_equity * 100
        s = 3 if d < cut[0] else 0 if d <= cut[1] else -2 if d <= cut[2] else -5
        r.add(Item(G, "부채비율", _pct(d, 0), s, "3 ~ -5", rule_d))

    # 이자보상배율
    rule_i = "3배 이상 5 / 1~3배 2 / 1배 미만 0"
    if sector:
        r.add(Item(G, "이자보상배율", "해당 없음", 0, "-", "",
                   f"금융업({sector})은 이자비용이 영업원가라 평가하지 않음"))
    elif f.op_income_ann is None:
        r.add(Item(G, "이자보상배율", "-", 0, "5", rule_i, "영업이익 확인 불가"))
    elif f.interest_expense_ann is None:
        r.add(Item(G, "이자보상배율", "-", 0, "5", rule_i, "이자비용 항목을 찾지 못함"))
    elif f.interest_expense_ann <= 0:
        r.add(Item(G, "이자보상배율", "이자비용 없음", 5, "5", rule_i, f.interest_label))
    else:
        icr = f.op_income_ann / f.interest_expense_ann
        s = 5 if icr >= 3 else 2 if icr >= 1 else 0
        r.add(Item(G, "이자보상배율", f"{icr:.1f}배", s, "5", rule_i, f.interest_label))

    # 손실 감점
    n_loss, detail, missing_gp = 0, [], False
    for year, op, gp in f.loss_history:
        if op is not None and op < 0:
            n_loss += 1
            detail.append(f"{year} 영업손실")
        if gp is None:
            missing_gp = True
        elif gp < 0:
            n_loss += 1
            detail.append(f"{year} 매출총손실")
    pen = -min(n_loss * 2, 10)
    note = "매출총이익을 따로 공시하지 않는 회사는 영업손실만 반영" if missing_gp else ""
    years = ", ".join(str(y) for y, _, _ in f.loss_history) or "-"
    r.add(Item(G, "손실 감점", ", ".join(detail) if detail else f"없음 ({years})", pen, "최대 -10",
               "최근 3개 사업연도 영업손실·매출총손실 발생 건당 -2", note))

    r.raw_total = sum(i.score for i in r.items)
    r.total = float(min(max(r.raw_total, 0), 30))
    return r
