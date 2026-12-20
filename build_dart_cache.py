"""
OpenDART 재무 데이터를 미리 받아 data/ 폴더에 저장한다 (GitHub Actions에서 매일 실행).

- data/corp_codes.csv   : 상장사 목록 (매번 새로 받음)
- data/fundamentals.json: 종목별 재무 값 (주가와 무관한 값만)

한 번에 전 종목을 다 받지 않고, 받은 지 STALE_DAYS일이 지난 종목(또는 아직 없는 종목)부터
MAX_CALLS 호출 한도 안에서 갱신한다. OpenDART 일일 한도(약 2만 건)를 넘지 않기 위해서다.
"""
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import data_sources as ds  # noqa: E402

KEY = os.environ.get("DART_API_KEY", "").strip()
MAX_CALLS = int(os.environ.get("MAX_CALLS", "15000"))
STALE_DAYS = int(os.environ.get("STALE_DAYS", "7"))
MAX_MINUTES = float(os.environ.get("MAX_MINUTES", "200"))   # 이 시간이 지나면 저장하고 끝냄
CHECKPOINT_EVERY = int(os.environ.get("CHECKPOINT_EVERY", "300"))  # 이 종목 수마다 저장소에 중간 저장
GIT_CHECKPOINT = os.environ.get("GIT_CHECKPOINT") == "1"
sys.stdout.reconfigure(line_buffering=True)  # 로그가 실시간으로 보이게
WORKERS = int(os.environ.get("WORKERS", "12"))  # 동시에 받을 종목 수
# 해외 서버에서는 OpenDART가 연결 하나당 약 13KB/s로 느려서, 여러 종목을 동시에 받는다.


PERMANENT = ("정기보고서",)  # 다시 받아도 결과가 같은 실패(상장폐지 등) → 7일마다만 재시도


def _mask(text: str) -> str:
    """오류 문구에 들어간 OpenDART 인증키를 가린다 (data/ 파일은 공개 저장소에 올라간다)."""
    text = re.sub(r"(crtfc_key=)[^&\s'\")]+", r"\1(가림)", str(text))
    return text.replace(KEY, "(가림)") if KEY else text


def _clean(x):
    """JSON에 NaN이 들어가지 않게 None으로 바꾼다."""
    if isinstance(x, float) and x != x:
        return None
    if isinstance(x, str):
        return _mask(x)
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_clean(v) for v in x]
    return x


def save(store: dict) -> None:
    # 주의: store["items"]를 새 dict로 바꾸면 main()의 items 변수와 연결이 끊겨
    # 이후 결과가 저장되지 않는다. 저장할 때만 정리한 사본을 만든다.
    ds.DATA_DIR.mkdir(exist_ok=True)
    store["updated_at"] = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M KST")
    ds.FUND_FILE.write_text(json.dumps(_clean(store), ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                            encoding="utf-8")


def git_checkpoint(note: str) -> None:
    """중간 결과를 저장소에 올린다 (작업이 중간에 끊겨도 받은 만큼은 남도록)."""
    if not GIT_CHECKPOINT:
        return
    run = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True)  # noqa: E731
    run("add", "data/")
    if run("diff", "--cached", "--quiet").returncode == 0:
        return
    run("commit", "-m", f"DART 재무 데이터 갱신 ({note})")
    for _ in range(3):
        if run("push").returncode == 0:
            print(f"  ↳ 저장소에 중간 저장 완료 ({note})")
            return
        run("pull", "--rebase", "-X", "theirs")
    print("  ↳ 중간 저장 push 실패 (다음 저장 때 다시 시도)")


def main() -> int:
    started = time.monotonic()
    if not KEY:
        print("DART_API_KEY가 없습니다. GitHub 저장소 Settings → Secrets에 넣어 주세요.")
        return 1

    corps = ds.load_corp_list(KEY, force=True)
    ds.DATA_DIR.mkdir(exist_ok=True)
    corps.to_csv(ds.CORP_FILE, index=False)
    print(f"상장사 목록 {len(corps):,}개 저장")

    store = ds.load_cached_fundamentals() or {"items": {}}
    items = store["items"]
    codes = set(corps["stock_code"])
    for gone in [c for c in items if c not in codes]:  # 상장폐지 등
        del items[gone]

    cutoff = (date.today() - timedelta(days=STALE_DAYS)).isoformat()
    def stale(c):
        v = items.get(c, {})
        # 예전 형식(연도별 실적이 없는) 데이터도 다시 받는다
        if v and not v.get("ok") and not any(p in v.get("error", "") for p in PERMANENT):
            return True  # 접속 시간초과 같은 일시적 실패는 다음 실행 때 바로 다시 받는다
        return v.get("fetched_at", "") < cutoff or (v.get("ok") and "hist" not in v)

    todo = corps[[stale(c) for c in corps["stock_code"]]].copy()
    def order(c):
        v = items.get(c, {})
        transient = bool(v) and not v.get("ok") and not any(p in v.get("error", "") for p in PERMANENT)
        return ("" if transient else "1") + v.get("fetched_at", "")
    todo["_age"] = [order(c) for c in todo["stock_code"]]
    todo = todo.sort_values("_age")  # 일시적 실패 → 없는 종목 → 오래된 종목 순
    print(f"갱신 대상 {len(todo):,}개 (기준: 일시적 실패, {STALE_DAYS}일 경과 또는 신규)")

    def fetch_one(row) -> dict:
        try:
            raw = ds.fetch_fundamentals_raw(KEY, row["corp_code"])
            raw["ok"] = True
        except ds.DataError as e:
            raw = {"ok": False, "error": _mask(e)}
        except Exception as e:  # noqa: BLE001
            raw = {"ok": False, "error": _mask(f"{type(e).__name__}: {e}")}
        raw["fetched_at"] = date.today().isoformat()
        raw["corp_name"] = row["corp_name"]
        return raw

    fatal = ("오류 020", "오류 010", "오류 011", "오류 901")  # 한도 초과·키 문제

    # 재무 값은 있는데 발행주식수만 빠진 종목은 주식수만 다시 받는다 (1건씩, 응답이 작음)
    corp_of = dict(zip(corps["stock_code"], corps["corp_code"]))
    fix = [c for c, v in items.items() if v.get("ok") and not v.get("shares") and c in corp_of
           and "hist" in v and ds.report_of(v.get("report_label"))]
    if fix:
        print(f"발행주식수 보충 대상 {len(fix):,}개")

        def fix_one(code):
            year, rc = ds.report_of(items[code]["report_label"])
            try:
                return code, ds._shares_fields(KEY, corp_of[code], year, rc)
            except Exception as e:  # noqa: BLE001
                return code, {"shares": None, "shares_status": _mask(f"{type(e).__name__}: {e}")}

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            got = list(pool.map(fix_one, fix))
        for code, fields in got:
            items[code].pop("shares_status", None)
            items[code].update(fields)
        filled = sum(1 for _, f in got if f.get("shares"))
        reasons = {}
        for _, f in got:
            if not f.get("shares"):
                reasons[f["shares_status"]] = reasons.get(f["shares_status"], 0) + 1
        print(f"  ↳ {filled:,}개 채움, 못 채운 이유: {reasons}")
        save(store)
        git_checkpoint("발행주식수 보충")

    # 업종코드(금융업 구분용)가 없는 종목은 기업개황에서 받는다 (1건씩, 응답이 작음)
    def fill_industry(note: str) -> None:
        need = [c for c, v in items.items() if v.get("ok") and "induty_code" not in v and c in corp_of]
        room = max(0, MAX_CALLS - ds.DART_CALLS - 3000)  # 재무 수집 몫은 남겨 둔다
        need = need[:room]
        if not need:
            return
        print(f"업종코드 보충 대상 {len(need):,}개")

        def one(code):
            try:
                return code, ds.get_induty_code(KEY, corp_of[code])
            except ds.DataError:
                raise
            except Exception:  # noqa: BLE001
                return code, None  # 일시적 실패 → 다음 실행 때 다시

        got = 0
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for code, ind in pool.map(one, need):
                if ind is not None:
                    items[code]["induty_code"] = ind
                    got += 1
        print(f"  ↳ {got:,}개 채움")
        save(store)
        git_checkpoint(f"업종코드 보충{note}")

    try:
        fill_industry("")
    except ds.DataError as e:
        print("업종코드 보충 중단:", _mask(e))

    rows = [r for _, r in todo.iterrows()]
    done = ok = 0
    stop_reason = ""
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for start in range(0, len(rows), CHECKPOINT_EVERY):
            if ds.DART_CALLS > MAX_CALLS - CHECKPOINT_EVERY * 4:
                stop_reason = f"호출 한도 {MAX_CALLS:,}건 근처 도달"
                break
            if (time.monotonic() - started) / 60 > MAX_MINUTES:
                stop_reason = f"실행 시간 {MAX_MINUTES:.0f}분 도달"
                break
            chunk = rows[start:start + CHECKPOINT_EVERY]
            for row, raw in zip(chunk, pool.map(fetch_one, chunk)):
                err = raw.get("error", "")
                if any(f in err for f in fatal):
                    stop_reason = err  # 이 종목은 저장하지 않고 다음 실행에서 다시 받음
                    continue
                prev_ind = items.get(row["stock_code"], {}).get("induty_code")
                if raw.get("ok") and prev_ind is not None:
                    raw["induty_code"] = prev_ind  # 업종코드는 다시 받지 않고 이어 쓴다
                items[row["stock_code"]] = raw
                done += 1
                ok += bool(raw.get("ok"))
            mins = (time.monotonic() - started) / 60
            print(f"  … {done:,}/{len(todo):,}개 처리 (성공 {ok:,}), 호출 {ds.DART_CALLS:,}건, {mins:.0f}분 경과")
            save(store)
            git_checkpoint(f"{done:,}개 처리")
            if stop_reason:
                break

    if not stop_reason:
        try:
            fill_industry(" (신규 종목)")
        except ds.DataError as e:
            print("업종코드 보충 중단:", _mask(e))
    save(store)
    git_checkpoint("완료" if not stop_reason else "중단")
    have = sum(1 for v in items.values() if v.get("ok"))
    print(f"이번 실행: {done:,}개 처리, 성공 {ok:,}개, OpenDART 호출 {ds.DART_CALLS:,}건")
    print(f"저장된 종목: {len(items):,}개 (재무 값 있음 {have:,}개) / 상장사 {len(corps):,}개")
    if stop_reason:
        print("중단 사유:", stop_reason)
    return 1 if any(c in stop_reason for c in ("오류 010", "오류 011", "오류 901")) else 0


if __name__ == "__main__":
    sys.exit(main())
