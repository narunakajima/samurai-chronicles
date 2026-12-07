#!/usr/bin/env python3
"""冒頭動画（Muse 生成）の到着を Drive の同期フォルダで見張る。

使い方（run_in_background: true で起動する）:
  python3 sc_wait_opening.py --episode ep132 [--interval 60] [--timeout-min 180]

Drive のルート（マイドライブ直下）と ep{NNN} フォルダの両方を見て、
ep{NNN}_opening_main*.mp4 と ep{NNN}_opening_shorts*.mp4 が両方そろったら
（サイズが2回続けて同じ＝同期の書き込みが終わったら）、見つけたパスを表示して終了する。

終了コード: 0=到着、3=時間切れ、1=引数・フォルダの誤り

背景（2026-12-07・ep132）: 以前は手順書に zsh の until ループを書いていたが、
zsh ではマッチしないグロブがエラー（nomatch）になり、その行の ls 全体が失敗するため、
ルートにファイルが届いても ep{NNN} 側の未マッチで判定が常に偽になり、約35分気づかなかった。
シェルに依存しないよう Python の glob で判定する。
"""

import argparse
import glob
import os
import sys
import time

DRIVE_ROOT = os.path.expanduser(
    "~/Library/CloudStorage/GoogleDrive-naru.nakajima@gmail.com/マイドライブ"
)
SC_DIR = os.path.join(DRIVE_ROOT, "samurai-chronicles")
ROLES = ("main", "shorts")


def find(ep: str, role: str) -> list:
    hits = []
    for base in (DRIVE_ROOT, os.path.join(SC_DIR, ep)):
        hits += glob.glob(os.path.join(glob.escape(base), f"{ep}_opening_{role}*.mp4"))
    return sorted(hits)


def snapshot(ep: str) -> dict:
    """役割ごとに見つかったファイルとサイズ。片方でも無ければ None。"""
    snap = {}
    for role in ROLES:
        hits = find(ep, role)
        if not hits:
            return None
        snap[role] = tuple((p, os.path.getsize(p)) for p in hits)
    return snap


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", required=True)
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--timeout-min", type=int, default=180)
    a = ap.parse_args()

    if not os.path.isdir(SC_DIR):
        print(f"Drive の同期フォルダが見つかりません: {SC_DIR}")
        sys.exit(1)

    deadline = time.time() + a.timeout_min * 60
    prev = None
    while time.time() < deadline:
        cur = snapshot(a.episode)
        if cur is not None and cur == prev:
            print("OPENING_ARRIVED")
            for role in ROLES:
                for p, size in cur[role]:
                    print(f"  {role}: {p} ({size} bytes)")
            sys.exit(0)
        prev = cur
        time.sleep(a.interval if cur is None else 15)
    print(f"TIMEOUT: {a.timeout_min}分待っても {a.episode} の冒頭動画が2本そろいませんでした")
    sys.exit(3)


if __name__ == "__main__":
    main()
