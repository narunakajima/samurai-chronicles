#!/usr/bin/env python3
"""
sc_cost.py — H1 費用の自動記録（LW の rates.json + record_call() 方式を SC に展開）

- record_call(model, usage=None, episode="", step="", note="") を API 呼び出しの直後に呼ぶと、
  team/rates.json の単価で費用を概算し、team/cost_log.jsonl に1行追記する。
- 記録に失敗しても例外は投げない（制作の挙動を変えない）。
- usage は response.usage_metadata（prompt_token_count / candidates_token_count）または
  REST の usageMetadata(dict)。取れないときはモデルの per_image_1k / per_call で概算し、estimated=true。

CLI:
  python3 sc_cost.py summary [YYYY-MM]             月・モデル別の概算
  python3 sc_cost.py reconcile YYYY-MM 請求額円     請求額との突き合わせ（差分と乖離率を cost_reconcile.jsonl に記録）
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).parent
RATES = HERE / "team" / "rates.json"
LOG = HERE / "team" / "cost_log.jsonl"
RECON = HERE / "team" / "cost_reconcile.jsonl"
JST = timezone(timedelta(hours=9))


def _tok(usage, *names):
    for n in names:
        v = usage.get(n) if isinstance(usage, dict) else getattr(usage, n, None)
        if isinstance(v, (int, float)):
            return int(v)
    return 0


def _rates():
    return json.loads(RATES.read_text(encoding="utf-8"))


def record_call(model, usage=None, episode="", step="", note=""):
    try:
        r = _rates()
        m = r["models"].get(model)
        tin = _tok(usage, "prompt_token_count", "promptTokenCount") if usage else 0
        tout = _tok(usage, "candidates_token_count", "candidatesTokenCount") if usage else 0
        est = False
        if m is None:
            usd = 0.0
            est = True
            note = (note + " 単価未登録").strip()
        elif tin or tout:
            usd = tin / 1e6 * m.get("in_per_m", 0) + tout / 1e6 * m.get("out_per_m", 0)
        else:
            usd = m.get("per_image_1k") or m.get("per_call") or 0.0
            est = True
        row = {
            "ts": datetime.now(JST).isoformat(timespec="seconds"),
            "model": model, "in_tokens": tin, "out_tokens": tout,
            "usd": round(usd, 6), "estimated": est,
            "episode": episode or os.environ.get("SC_EPISODE", ""),
            "step": step, "script": Path(sys.argv[0]).name, "note": note,
        }
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  記録失敗で制作を止めない
        pass


def _rows(month=None):
    if not LOG.exists():
        return []
    out = []
    for line in LOG.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if not month or d.get("ts", "").startswith(month):
            out.append(d)
    return out


def cmd_summary(month):
    rows = _rows(month)
    by = {}
    for d in rows:
        b = by.setdefault(d["model"], [0, 0.0, 0])
        b[0] += 1
        b[1] += d["usd"]
        b[2] += 1 if d.get("estimated") else 0
    jpy = _rates().get("_usd_jpy", 155)
    tot = sum(v[1] for v in by.values())
    for k, v in sorted(by.items(), key=lambda x: -x[1][1]):
        print(f"{k}: {v[0]}回 ${v[1]:.2f}（うち概算{v[2]}回）")
    print(f"合計: ${tot:.2f}（約{tot * jpy:,.0f}円・為替{jpy}円）")


def cmd_reconcile(month, billed_jpy):
    jpy = _rates().get("_usd_jpy", 155)
    est = sum(d["usd"] for d in _rows(month)) * jpy
    diff = billed_jpy - est
    rate = (diff / billed_jpy * 100) if billed_jpy else 0.0
    row = {"month": month, "billed_jpy": billed_jpy, "recorded_jpy": round(est),
           "diff_jpy": round(diff), "unrecorded_pct": round(rate, 1),
           "at": datetime.now(JST).isoformat(timespec="seconds")}
    with RECON.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"請求 {billed_jpy:,.0f}円 / 記録 {est:,.0f}円 / 差 {diff:,.0f}円（未記録 {rate:.1f}%）")
    if abs(rate) > 20:
        print("⚠️ 乖離が20%超。rates.json の単価か、記録の挿入漏れ（請求にSC以外のプロジェクトが混ざっていないかも）を確認する")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["summary"]:
        cmd_summary(a[1] if len(a) > 1 else datetime.now(JST).strftime("%Y-%m"))
    elif a[:1] == ["reconcile"] and len(a) == 3:
        cmd_reconcile(a[1], float(a[2]))
    else:
        print(__doc__)
