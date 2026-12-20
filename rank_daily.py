"""
전 종목 총점을 계산해 상위 종목을 data/ 폴더에 저장한다 (GitHub Actions에서 매일 0시 실행).

- 점수 계산은 앱(app.py)과 똑같은 함수·순서를 쓴다 (시세·PER·수급은 네이버, 재무는 data/fundamentals.json).
- data/daily_top.json        : 가장 최근 집계 결과 (상위 TOP_N개)
- data/daily_top_history.csv : 날짜별 상위 5개 기록 (같은 날짜로 다시 돌리면 덮어씀)
"""
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import data_sources as ds  # noqa: E402
from scoring import fundamental_score, technical_score  # noqa: E402

KST = timezone(timedelta(hours=9))
TOP_N = int(os.environ.get("TOP_N", "20"))          # 저장할 개수 (앱은 이 중 5개를 보여줌)
WORKERS = int(os.environ.get("WORKERS", "8"))       # 동시에 처리할 종목 수
LIMIT = int(os.environ.get("LIMIT", "0"))           # 테스트용: 앞에서 N개만 (0이면 전체)
STALE_PRICE_DAYS = 10                               # 마지막 거래일이 이보다 오래되면 거래정지로 보고 제외
TOP_FILE = ds.DATA_DIR / "daily_top.json"
HIST_FILE = ds.DATA_DIR / "daily_top_history.csv"
sys.stdout.reconfigure(line_buffering=True)


def universe(store: dict) -> pd.DataFrame:
    """앱의 종목 목록과 같은 기준 + 스팩 제외"""
    corps = ds.load_cached_corp_list()

    def keep(row):
        err = store["items"].get(row["stock_code"], {}).get("error", "")
        return "정기보고서" not in err and "스팩" not in row["corp_name"]

    corps = corps[[keep(r) for _, r in corps.iterrows()]].reset_index(drop=True)
    return corps.head(LIMIT) if LIMIT else corps


def with_retry(fn, *args, tries=3):
    for i in range(tries):
        try:
            return fn(*args)
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(1.5 * (i + 1))


def score_one(code: str, name: str, raw: dict | None, today) -> dict:
    """app.py의 '데이터 수집' 부분과 같은 순서로 점수를 낸다."""
    out = {"code": code, "name": name}
    try:
        px = with_retry(ds.get_prices, code)
    except Exception as e:  # noqa: BLE001
        return {**out, "error": f"시세: {e}"}
    last_day = px.index[-1].date()
    if (today - last_day).days > STALE_PRICE_DAYS:
        return {**out, "error": f"거래정지 추정 (마지막 거래일 {last_day})"}
    close = float(px["close"].iloc[-1])

    fund, shares = None, None
    if raw and raw.get("ok"):
        fund, _ = ds.fundamentals_from_raw(raw, close)
        shares = getattr(fund, "shares", None)

    try:
        ind = with_retry(ds.get_naver_indicators, code)
    except Exception:  # noqa: BLE001
        ind = {}
    if fund is not None:
        fund.per_naver, fund.eps_naver = ind.get("per"), ind.get("eps")
        fund.per_naver_date = ind.get("per_date", "")
        if not fund.market_cap and ind.get("market_cap"):
            fund.market_cap = ind["market_cap"]  # 금융업 PBR 계산용
    if not shares and ind.get("market_cap"):
        shares = ind["market_cap"] / close

    nb, _ = ds.get_net_buy_20d(code)
    tech = technical_score(px, nb, shares)
    fs = fundamental_score(fund) if fund else None
    trend = sum(i.score for i in tech.items if i.group == "② 추세전환")
    return {
        **out,
        "total": round(tech.total + (fs.total if fs else 0), 1),
        "tech": round(tech.total, 1),
        "fund": round(fs.total, 1) if fs else None,
        "trend": round(trend, 1),
        "close": round(close),
        "price_date": last_day.isoformat(),
        "days": len(px),
    }


def git_push(note: str) -> None:
    if os.environ.get("GIT_PUSH") != "1":
        return
    run = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True)  # noqa: E731
    run("add", str(TOP_FILE), str(HIST_FILE))
    if run("diff", "--cached", "--quiet").returncode == 0:
        print("바뀐 내용이 없어 저장하지 않습니다.")
        return
    run("commit", "-m", f"일일 상위 종목 집계 ({note})")
    for _ in range(3):
        if run("push").returncode == 0:
            print("저장소에 저장 완료")
            return
        run("pull", "--rebase", "-X", "theirs")
    print("push 실패")
    sys.exit(1)


def main() -> int:
    started = time.monotonic()
    now = datetime.now(KST)
    store = ds.load_cached_fundamentals() or {"items": {}}
    corps = universe(store)
    print(f"평가 대상 {len(corps):,}개 종목")

    rows = list(corps[["stock_code", "corp_name"]].itertuples(index=False))

    def job(r):
        try:
            return score_one(r.stock_code, r.corp_name, store["items"].get(r.stock_code), now.date())
        except Exception as e:  # noqa: BLE001
            return {"code": r.stock_code, "name": r.corp_name, "error": f"{type(e).__name__}: {e}"}

    results = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for i, res in enumerate(pool.map(job, rows), 1):
            results.append(res)
            if i % 200 == 0:
                print(f"  … {i:,}/{len(rows):,}개 ({(time.monotonic() - started) / 60:.0f}분)")

    ok = [r for r in results if "total" in r]
    failed = [r for r in results if "total" not in r]
    ok.sort(key=lambda r: (-r["total"], -r["tech"], r["code"]))
    for rank, r in enumerate(ok, 1):
        r["rank"] = rank
    top = ok[:TOP_N]
    price_date = max((r["price_date"] for r in ok), default="")

    errors = {}
    for r in failed:
        key = r["error"].split(":")[0].split(" (")[0]
        errors[key] = errors.get(key, 0) + 1

    ds.DATA_DIR.mkdir(exist_ok=True)
    TOP_FILE.write_text(json.dumps({
        "as_of": now.strftime("%Y-%m-%d %H:%M KST"),
        "date": now.strftime("%Y-%m-%d"),
        "price_date": price_date,
        "fund_updated_at": store.get("updated_at", ""),
        "scanned": len(ok),
        "failed": len(failed),
        "failed_reasons": errors,
        "top": top,
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    hist = pd.DataFrame([{"date": now.strftime("%Y-%m-%d"), "price_date": r["price_date"], "rank": r["rank"],
                          "code": r["code"], "name": r["name"], "total": r["total"], "tech": r["tech"],
                          "fund": r["fund"]} for r in top[:5]])
    if HIST_FILE.exists():
        old = pd.read_csv(HIST_FILE, dtype={"code": str})
        hist = pd.concat([old[old["date"] != now.strftime("%Y-%m-%d")], hist])
    hist.to_csv(HIST_FILE, index=False)

    mins = (time.monotonic() - started) / 60
    print(f"완료: {len(ok):,}개 평가, {len(failed):,}개 제외 {errors}, {mins:.0f}분 소요")
    for r in top[:5]:
        print(f"  {r['rank']}위 {r['name']}({r['code']}) {r['total']}점 = 기술 {r['tech']} + 기본 {r['fund']}")
    git_push(now.strftime("%Y-%m-%d"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
