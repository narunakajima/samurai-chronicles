#!/usr/bin/env python3
"""
sc_proxy_metrics.py — L1 代理指標（公開後3日・7日時点の指標を日次データから組み直して記録）

LW の L1 を SC の分析ソースに合わせたもの。sc_yt_analyze.py が既に持つ日次集計
（Reporting API の CSV、Pacific 日付、欠損日の扱い）を再利用し、14日窓と同じ有効性ルールで
3日・7日窓の値を出して team/proxy_metrics.jsonl に追記する（同じ 回×窓 は上書き）。

項目（SC のソースで組み直せるもの。マーカス判断）:
  impressions / ctr_pct        reach レポート（日次）から。窓内の合計と、クリック加重 CTR
  engaged_views / watch_min    combined レポート（日次）から。窓内の合計
  subscriber_engaged_ratio     combined の subscribed_status から（登録者の engaged 比率）
組み直せないもの: 平均視聴率（日次では加重できない）→ 記録しない。views は自動再生込みで不安定なため使わない。
起点は sc_yt_analyze と同じ「初回インプレッション日」。窓の全日付が reach データに存在しない回は記録しない（欠損日）。
使い方: python3 sc_proxy_metrics.py [--windows 3,7]
"""
import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import sc_yt_analyze as a

OUT = Path(__file__).parent / "team" / "proxy_metrics.jsonl"
JST = timezone(timedelta(hours=9))


def _d(s):
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def build(windows):
    ep_map = a.build_episode_map()
    vid_by_ep = {v["episode_id"]: k for k, v in ep_map.items()}
    pac_dates = a.build_pacific_publish_dates()
    reach = a.aggregate_daily_reach()
    comb = a.aggregate_daily_combined()
    first = a.build_first_impression_dates(reach)
    present = {d for (_v, d) in reach.keys()}
    last = {}
    for (v, d) in reach.keys():
        last[v] = max(last.get(v, ""), d)
    rows = []
    for ep, vid in sorted(vid_by_ep.items()):
        pac = pac_dates.get(ep)
        start_s = first.get(vid)
        if not pac or not start_s:
            continue
        start = _d(start_s)
        if not 0 <= (start - _d(pac)).days <= 1 or pac not in present:
            continue
        for w in windows:
            days = [(start + timedelta(days=i)).strftime("%Y%m%d") for i in range(w)]
            if last.get(vid, "") < days[-1] or any(x not in present for x in days):
                continue
            impr = sum(reach.get((vid, x), {}).get("impressions", 0) for x in days)
            clicks = sum(reach.get((vid, x), {}).get("clicks", 0.0) for x in days)
            eng = wm = sub = 0
            for (v, d, st), c in comb.items():
                if v == vid and d in days:
                    eng += c["engaged"]
                    wm += c["watch_min"]
                    if st == "subscribed":
                        sub += c["engaged"]
            rows.append({
                "episode": ep, "window_days": w, "start": start_s,
                "impressions": impr, "ctr_pct": round(clicks / impr * 100, 2) if impr else None,
                "engaged_views": eng, "watch_min": round(wm, 1),
                "subscriber_engaged_ratio": round(sub / eng, 3) if eng else None,
                "recorded_at": datetime.now(JST).isoformat(timespec="seconds"),
            })
    return rows


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--windows", default="3,7")
    args = p.parse_args()
    windows = [int(x) for x in args.windows.split(",")]
    new = build(windows)
    keep = []
    if OUT.exists():
        keys = {(r["episode"], r["window_days"]) for r in new}
        for line in OUT.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if (r["episode"], r["window_days"]) not in keys:
                keep.append(r)
    with OUT.open("w", encoding="utf-8") as f:
        for r in keep + new:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"記録: {len(new)}行（窓 {windows}）→ {OUT}")


if __name__ == "__main__":
    sys.exit(main())
