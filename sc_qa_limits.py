"""team/qa_limits.json（再生成・再試行の上限の正本）を読む小さなヘルパー。

読めない・キーが無いときは、渡された既定値を使う（スクリプトが止まらないように）。
"""
import json
from pathlib import Path

_PATH = Path(__file__).parent / "team" / "qa_limits.json"


def qa_limit(key: str, default: int) -> int:
    try:
        v = json.loads(_PATH.read_text(encoding="utf-8")).get(key, default)
        return int(v) if int(v) >= 1 else default
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------------------
# G1 状態の1か所化（2026-11-30、handoff 2026-11-30-015）
# LW の上限判定の考え方を SC に取り込む（参照用ヘルパー。呼ばない限り既存工程の挙動は変わらない）:
#   - 上限の正本は team/qa_limits.json。使った回数は team/work_log.jsonl の retries の累計。
#   - reset は baseline 方式: 履歴は消さず、team/qa_state.json の基準時刻より後の累計だけを数える。
#   - 編集長 reset は「編集長決定工程」（EDITOR_RESET_STEPS）だけ・同じ回×工程につき1回まで。
#   - 進行中案件の状態は team/session_state.json（既存）、QA の reset 記録は team/qa_state.json（新規）。
# 使い方: python3 sc_qa_limits.py check ep130 3B thumbnail_auto_regenerate
#         python3 sc_qa_limits.py reset ep130 3B --by sc-manager --reason "..."
# ---------------------------------------------------------------------------
EDITOR_RESET_STEPS = {"1.5", "2A", "3A", "3B", "5C"}  # 編集長決定工程（マーカス判断。SCの工程名に合わせた）
_STATE = Path(__file__).parent / "team" / "qa_state.json"
_WORK_LOG = Path(__file__).parent / "team" / "work_log.jsonl"


def _load_state() -> dict:
    try:
        d = json.loads(_STATE.read_text(encoding="utf-8"))
        d.setdefault("baselines", {})
        d.setdefault("editor_resets", {})
        return d
    except Exception:  # noqa: BLE001
        return {"baselines": {}, "editor_resets": {}}


def used_count(episode: str, step: str) -> int:
    """baseline 以降の retries 累計（work_log の同じ回×工程）。"""
    base = _load_state()["baselines"].get(f"{episode}:{step}", "")
    total = 0
    try:
        for line in _WORK_LOG.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if r.get("episode") == episode and str(r.get("step")) == step and r.get("ts", "") > base:
                total += int(r.get("retries") or 0)
    except Exception:  # noqa: BLE001
        pass
    return total


def over_limit(episode: str, step: str, limit_key: str, default: int = 1) -> bool:
    return used_count(episode, step) >= qa_limit(limit_key, default)


def editor_reset(episode: str, step: str, by: str, reason: str) -> str:
    """編集長 reset。編集長決定工程だけ・1回まで。結果を文字列で返す。"""
    from datetime import datetime, timedelta, timezone
    if by not in ("sc-manager", "editor"):
        return "拒否: 編集長（sc-manager）だけが reset できる"
    if step not in EDITOR_RESET_STEPS:
        return f"拒否: 工程 {step} は編集長決定工程ではない（{sorted(EDITOR_RESET_STEPS)}）"
    s = _load_state()
    key = f"{episode}:{step}"
    if s["editor_resets"].get(key):
        return "拒否: この回×工程の編集長 reset は1回まで（済み）。人に報告する"
    now = datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")
    s["baselines"][key] = now
    s["editor_resets"][key] = {"at": now, "by": by, "reason": reason}
    _STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    return f"reset しました: {key}（baseline={now}）"


if __name__ == "__main__":
    import sys
    a = sys.argv[1:]
    if a[:1] == ["check"] and len(a) == 4:
        over = over_limit(a[1], a[2], a[3])
        print(f"使用 {used_count(a[1], a[2])} / 上限 {qa_limit(a[3], 1)} → {'上限到達（エスカレーション）' if over else '範囲内'}")
    elif a[:1] == ["reset"] and len(a) >= 3:
        by = a[a.index("--by") + 1] if "--by" in a else ""
        reason = a[a.index("--reason") + 1] if "--reason" in a else ""
        print(editor_reset(a[1], a[2], by, reason))
    else:
        print(__doc__)
