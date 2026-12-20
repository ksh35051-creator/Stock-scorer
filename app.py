"""
국내주식 점수 평가 앱 (기술적 분석 70 + 기본적 분석 30)
실행:  streamlit run app.py
"""
import json
import os
import re
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

import data_sources as ds
from scoring import add_indicators, fundamental_score, technical_score

st.set_page_config(page_title="국내주식 점수 평가", page_icon="📈", layout="wide")

KEY_FILE = Path(__file__).parent / ".cache" / "dart_key.txt"


# ── API 키 ──────────────────────────────────────────────────────
# Streamlit Community Cloud에서는 앱 코드가 /mount/src 아래에서 실행된다.
IS_CLOUD = str(Path(__file__).resolve()).startswith("/mount/src")


def server_key() -> str:
    """서버(Streamlit Secrets 또는 환경변수)에 저장된 키. 화면에는 절대 내보내지 않는다."""
    try:
        if "DART_API_KEY" in st.secrets:
            return str(st.secrets["DART_API_KEY"]).strip()
    except Exception:  # noqa: BLE001  (secrets 파일이 없는 경우)
        pass
    return os.environ.get("DART_API_KEY", "").strip()


def saved_key() -> str:
    return KEY_FILE.read_text().strip() if KEY_FILE.exists() else ""


with st.sidebar:
    st.header("설정")
    api_key = server_key()
    if ds.cache_available():
        st.caption("📦 재무 데이터: GitHub Actions가 매일 새벽 OpenDART에서 받아 둔 자료를 씁니다.")
    elif api_key:
        st.caption("🔑 서버에 저장된 OpenDART 인증키를 사용 중입니다.")
    else:
        api_key = st.text_input("OpenDART 인증키", value="" if IS_CLOUD else saved_key(),
                                type="password",
                                help="opendart.fss.or.kr 에서 무료로 발급받은 40자리 키")
        if not IS_CLOUD and st.button("이 컴퓨터에 키 저장", disabled=not api_key):
            KEY_FILE.write_text(api_key.strip())
            st.success("저장했습니다. 다음 실행부터 자동으로 입력됩니다.")
    st.divider()
    st.caption("점수는 정해둔 기준을 기계적으로 적용한 결과이며, 매수·매도 추천이 아닙니다.")

st.title("📈 국내주식 점수 평가")
st.warning(
    "**참고용 점수입니다. 종목 매수·매도 의견이 아닙니다.**  \n"
    "정해 둔 기준을 기계적으로 적용한 결과이며, 투자 판단과 그 책임은 본인에게 있습니다.  \n"
    "**금융회사(은행·증권·보험·카드·캐피탈)는 별도 기준**을 씁니다(PER 대신 PBR 할인율, 업권별 부채비율 등). "
    "그 밖의 업종별 특성은 반영하지 않았으니 참고만 해 주세요.",
    icon="⚠️",
)

if not api_key and not ds.cache_available():
    st.info("왼쪽에 OpenDART 인증키를 입력하면 시작할 수 있습니다.")
    st.stop()


def safe_msg(e) -> str:
    """오류 문구에서 인증키를 가린다 (공개 앱 화면에 키가 노출되지 않도록)."""
    text = re.sub(r"(crtfc_key=)[^&\s'\"]+", r"\1(가림)", str(e))
    if api_key:
        text = text.replace(api_key, "(가림)")
    return text


# ── 캐시된 데이터 함수 ───────────────────────────────────────────
@st.cache_data(ttl=3600, show_spinner="상장사 목록 불러오는 중…")
def corp_list(key):
    cached = ds.load_cached_corp_list()
    if cached is None:
        return ds.load_corp_list(key)
    store = ds.load_cached_fundamentals() or {"items": {}}

    def gone(code):  # 최근 정기보고서가 없는 회사(대부분 상장폐지)는 목록에서 뺀다
        err = store["items"].get(code, {}).get("error", "")
        return "정기보고서" in err

    return cached[[not gone(c) for c in cached["stock_code"]]].reset_index(drop=True)


@st.cache_data(ttl=600, show_spinner="재무 데이터 불러오는 중…")
def fund_store():
    return ds.load_cached_fundamentals()


@st.cache_data(ttl=1800, show_spinner="시세 불러오는 중…")
def prices(code):
    return ds.get_prices(code)


@st.cache_data(ttl=1800, show_spinner="네이버 지표 불러오는 중…")
def naver_ind(code):
    try:
        return ds.get_naver_indicators(code), ""
    except Exception as e:  # noqa: BLE001
        return {}, f"네이버 PER·시가총액을 불러오지 못했습니다: {e}"


@st.cache_data(ttl=1800, show_spinner="수급 불러오는 중…")
def net_buy(code):
    return ds.get_net_buy_20d(code)


@st.cache_data(ttl=600, show_spinner="재무제표 불러오는 중…")
def fundamentals(key, code, corp_code, close):
    store = fund_store()
    if store is not None:
        raw = store["items"].get(code)
        if raw is None:
            raise ds.DataError("미리 받아 둔 재무 데이터에 이 종목이 아직 없습니다. 매일 새벽 자동으로 채워집니다.")
        if not raw.get("ok"):
            raise ds.DataError(raw.get("error", "재무 데이터 없음"))
        f, w = ds.fundamentals_from_raw(raw, close)
        w.append(f"재무 데이터 수집일: {raw.get('fetched_at')}")
    else:
        f, w = ds.get_fundamentals(key, corp_code, close)
    return f, w, getattr(f, "shares", None)


try:
    corps = corp_list(api_key)
except Exception as e:  # noqa: BLE001
    msg = safe_msg(e)
    if "opendart" in msg and ("timed out" in msg or "Timeout" in msg or "Connection" in msg):
        st.error("OpenDART 서버에 접속하지 못했습니다(응답 없음). 잠시 후 다시 시도해 주세요.\n\n" + msg)
    else:
        st.error(f"상장사 목록을 불러오지 못했습니다. 인증키를 확인해 주세요.\n\n{msg}")
    st.stop()

# ── 첫 글자(초성·알파벳)로 종목 좁히기 ─────────────────────────────
CHOSEONG = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
DOUBLE = {"ㄲ": "ㄱ", "ㄸ": "ㄷ", "ㅃ": "ㅂ", "ㅆ": "ㅅ", "ㅉ": "ㅈ"}  # 쌍자음은 기본 자음에 묶음


def first_letter(name: str) -> str:
    c = str(name).strip()[:1]
    if "가" <= c <= "힣":
        ch = CHOSEONG[(ord(c) - 0xAC00) // 588]
        return DOUBLE.get(ch, ch)
    if c.isascii() and c.isalpha():
        return c.upper()
    return "기타"


corps = corps.assign(first=corps["corp_name"].map(first_letter))
st.session_state.setdefault("letter", "전체")


# ── 오늘의 총점 상위 5 (GitHub Actions가 매일 0시에 전 종목을 계산해 둔 결과) ──
@st.cache_data(ttl=600)
def daily_top():
    f = ds.DATA_DIR / "daily_top.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def show_stock(label: str):
    st.session_state["letter"] = "전체"
    st.session_state["stock_choice"] = label


top = daily_top()
if top and top.get("top"):
    with st.container(border=True):
        st.markdown("#### 🏆 총점 상위 5")
        st.caption(f"{top['as_of']} 집계 · 주가 기준일 {top['price_date']} · "
                   f"{top['scanned']:,}개 종목 평가 (스팩·거래정지 제외)")
        table = pd.DataFrame([{
            "순위": r["rank"], "종목": f"{r['name']} ({r['code']})", "총점": r["total"],
            "기술적": r["tech"], "기본적": r["fund"] if r["fund"] is not None else "-",
            "추세전환": "확인" if r["trend"] >= 20 else "미확인",
        } for r in top["top"][:5]])
        st.dataframe(table, hide_index=True, use_container_width=True)
        cols = st.columns(5)
        for col, r in zip(cols, top["top"][:5]):
            col.button(f"{r['rank']}. {r['name']}", key=f"top_{r['code']}", use_container_width=True,
                       on_click=show_stock, args=(f"{r['name']} ({r['code']})",))
        st.caption("버튼을 누르면 아래에 그 종목의 상세 점수가 나옵니다. "
                   "집계 이후 바뀐 주가·수급은 상세 점수에만 반영됩니다.")
present = set(corps["first"])
letters = (["전체"] + [c for c in "ㄱㄴㄷㄹㅁㅂㅅㅇㅈㅊㅋㅌㅍㅎ" if c in present]
           + [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c in present]
           + (["기타"] if "기타" in present else []))
if hasattr(st, "pills"):
    pick = st.pills("첫 글자로 찾기", letters, key="letter")
else:
    pick = st.radio("첫 글자로 찾기", letters, horizontal=True, key="letter")
pick = pick or "전체"  # 선택을 해제하면 전체
view = corps if pick == "전체" else corps[corps["first"] == pick].reset_index(drop=True)

labels = (view["corp_name"] + " (" + view["stock_code"] + ")").tolist()
if st.session_state.get("stock_choice") not in labels:
    st.session_state["stock_choice"] = "삼성전자 (005930)" if "삼성전자 (005930)" in labels else labels[0]
choice = st.selectbox(f"종목 선택 ({len(labels):,}개 · 이름이나 코드를 입력해 검색)", labels,
                      key="stock_choice")
row = view.iloc[labels.index(choice)]
code, corp_code, name = row["stock_code"], row["corp_code"], row["corp_name"]

# ── 데이터 수집 ──────────────────────────────────────────────────
try:
    px = prices(code)
except Exception as e:  # noqa: BLE001
    st.error(safe_msg(e))
    st.stop()

close = float(px["close"].iloc[-1])
warnings = []

try:
    fund, fwarn, shares = fundamentals(api_key, code, corp_code, close)
    warnings += fwarn
except Exception as e:  # noqa: BLE001
    fund, shares = None, None
    warnings.append(f"재무제표를 불러오지 못했습니다: {safe_msg(e)}")

ind, ind_msg = naver_ind(code)
if ind_msg:
    warnings.append(ind_msg)
if fund is not None:
    fund.per_naver, fund.eps_naver = ind.get("per"), ind.get("eps")
    fund.per_naver_date = ind.get("per_date", "")
    if not fund.market_cap and ind.get("market_cap"):
        fund.market_cap = ind["market_cap"]  # 금융업 PBR 계산용
if not shares and ind.get("market_cap"):
    shares = ind["market_cap"] / close  # 발행주식수 대신 시가총액 ÷ 현재가 (수급 강도 계산용)
if ind.get("per") is not None or ind.get("eps") is not None or ind.get("market_cap"):
    warnings = [w for w in warnings if "발행주식수를 찾지 못해" not in w]

nb, nb_msg = net_buy(code)
if nb_msg:
    warnings.append(nb_msg)

tech = technical_score(px, nb, shares)
warnings += tech.warnings
fs = fundamental_score(fund) if fund else None
total = tech.total + (fs.total if fs else 0)

# ── 요약 ────────────────────────────────────────────────────────
st.subheader(f"{name} ({code})")
TECH_LOW, FUND_LOW = 25, 10  # 이 점수 미만이면 연한 빨간색으로 주의 표시


def score_card(col, label, value, low, low_note):
    """점수 상자. 기준 미만이면 연한 빨간 배경과 주의 문구를 붙인다."""
    style = ("background:rgba(255,75,75,0.15);border:1px solid rgba(255,75,75,0.55);"
             if low else "border:1px solid rgba(128,128,128,0.25);")
    note = f'<div style="font-size:0.8rem;color:#ff4b4b;margin-top:2px">⚠️ {low_note}</div>' if low else ""
    col.markdown(
        f'<div style="{style}border-radius:8px;padding:8px 12px">'
        f'<div style="font-size:0.875rem;opacity:0.8">{label}</div>'
        f'<div style="font-size:2.1rem;line-height:1.25">{value}</div>{note}</div>',
        unsafe_allow_html=True,
    )


c1, c2, c3, c4 = st.columns(4)
c1.metric("총점", f"{total:.0f} / 100")
score_card(c2, "기술적 분석", f"{tech.total:.0f} / 70", tech.total < TECH_LOW,
           f"{TECH_LOW}점 미만 · 주의 필요")
score_card(c3, "기본적 분석", f"{fs.total:.0f} / 30" if fs else "계산 불가",
           fs is not None and fs.total < FUND_LOW, f"{FUND_LOW}점 미만 · 주의 필요")
c4.metric("현재가", f"{close:,.0f}원", help=f"기준일 {px.index[-1]:%Y-%m-%d}")

trend = sum(i.score for i in tech.items if i.group == "② 추세전환")
if trend < 20:
    st.warning(f"⚠️ 추세전환 미확인 — ② 추세전환 점수 {trend:.0f}/40점")
for w in warnings:
    if not w.startswith("추세전환 미확인"):
        st.caption(f"• {w}")

# ── 차트 ────────────────────────────────────────────────────────
df = add_indicators(px).tail(250)
fig = make_subplots(rows=3, cols=1, shared_xaxes=True, row_heights=[0.6, 0.2, 0.2],
                    vertical_spacing=0.03)
fig.add_trace(go.Candlestick(x=df.index, open=df["open"], high=df["high"], low=df["low"],
                             close=df["close"], name="주가",
                             increasing_line_color="#d62728", decreasing_line_color="#1f77b4"),
              row=1, col=1)
for n, color in ((20, "#ff9900"), (60, "#2ca02c"), (240, "#7f7f7f")):
    fig.add_trace(go.Scatter(x=df.index, y=df[f"ma{n}"], name=f"{n}일선",
                             line=dict(width=1.2, color=color)), row=1, col=1)
fig.add_trace(go.Bar(x=df.index, y=df["volume"], name="거래량", marker_color="#bbbbbb"), row=2, col=1)
fig.add_trace(go.Scatter(x=df.index, y=df["macd"], name="MACD", line=dict(color="#9467bd")), row=3, col=1)
fig.add_trace(go.Scatter(x=df.index, y=df["macd_signal"], name="시그널",
                         line=dict(color="#ff7f0e", dash="dot")), row=3, col=1)
fig.update_layout(height=650, xaxis_rangeslider_visible=False, margin=dict(t=10, b=10),
                  legend=dict(orientation="h", y=1.02))
fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
st.plotly_chart(fig, use_container_width=True)

# ── 항목별 점수 ──────────────────────────────────────────────────
st.markdown("### 기술적 분석 상세")
st.dataframe(tech.to_frame(), hide_index=True, use_container_width=True)

st.markdown("### 기본적 분석 상세")
if fs:
    st.caption(f"기준 보고서: {fund.report_label}")
    if getattr(fs, "sector", None):
        st.info(f"**금융업({fs.sector}) 기준 적용** — PER 대신 ROE를 반영한 PBR 할인율(7점), ROE 6점, "
                "업권별 부채비율 기준을 쓰고 유동비율·이자보상배율은 평가하지 않습니다.")
    st.dataframe(fs.to_frame(), hide_index=True, use_container_width=True)
    if fs.raw_total < 0:
        st.caption(f"감점 합계로 {fs.raw_total:.0f}점이 나와 0점으로 처리했습니다.")
else:
    st.info("재무 데이터가 없어 기본적 분석 점수를 계산하지 못했습니다.")
