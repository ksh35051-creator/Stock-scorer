"""
OpenDART 재무 데이터를 미리 받아 data/ 폴더에 저장한다 (GitHub Actions에서 매일 실행).

- data/corp_codes.csv   : 상장사 목록 (매번 새로 받음)
- data/fundamentals.json: 종목별 재무 값 (주가와 무관한 값만)

한 번에 전 종목을 다 받지 않고, 받은 지 STALE_DAYS일이 지난 종목(또는 아직 없는 종목)부터
MAX_CALLS 호출 한도 안에서 갱신한다. OpenDART 일일 한도(약 2만 건)를 넘지 않기 위해서다.
"""
import json
import os
import subprocess
import sys
import time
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
ds.DART_PACE_SEC = 0.1  # 분당 600회 이하로


def save(store: dict) -> None:
    ds.DATA_DIR.mkdir(exist_ok=True)
    store["updated_at"] = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M KST")
    ds.FUND_FILE.write_text(json.dumps(store, ensure_ascii=False, separators=(",", ":")),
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
    todo = corps[[items.get(c, {}).get("fetched_at", "") < cutoff for c in corps["stock_code"]]].copy()
    todo["_age"] = [items.get(c, {}).get("fetched_at", "") for c in todo["stock_code"]]
    todo = todo.sort_values("_age")  # 없는 종목 → 오래된 종목 순
    print(f"갱신 대상 {len(todo):,}개 (기준: {STALE_DAYS}일 경과 또는 신규)")

    done = ok = 0
    stop_reason = ""
    for _, row in todo.iterrows():
        if ds.DART_CALLS > MAX_CALLS - 30:
            stop_reason = f"호출 한도 {MAX_CALLS:,}건 도달"
            break
        if (time.monotonic() - started) / 60 > MAX_MINUTES:
            stop_reason = f"실행 시간 {MAX_MINUTES:.0f}분 도달"
            break
        try:
            raw = ds.fetch_fundamentals_raw(KEY, row["corp_code"])
            raw["ok"] = True
            ok += 1
        except ds.DataError as e:
            msg = str(e)
            if "오류 020" in msg or "오류 010" in msg or "오류 011" in msg or "오류 901" in msg:
                stop_reason = msg  # 한도 초과·키 문제: 더 돌려도 소용없음
                break
            raw = {"ok": False, "error": msg}
        except Exception as e:  # noqa: BLE001
            raw = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        raw["fetched_at"] = date.today().isoformat()
        raw["corp_name"] = row["corp_name"]
        items[row["stock_code"]] = raw
        done += 1
        if done % 50 == 0:
            mins = (time.monotonic() - started) / 60
            print(f"  … {done:,}/{len(todo):,}개 처리 (성공 {ok:,}), 호출 {ds.DART_CALLS:,}건, {mins:.0f}분 경과")
        if done % CHECKPOINT_EVERY == 0:
            save(store)
            git_checkpoint(f"{done:,}개 처리")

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
