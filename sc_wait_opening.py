#!/usr/bin/env python3
"""冒頭動画（Muse 生成）の到着を Drive の同期フォルダで見張る。

使い方（run_in_background: true で起動する）:
  python3 sc_wait_opening.py --episode ep132 [--interval 60] [--timeout-min 180]
  python3 sc_wait_opening.py --episode ep132 --have shorts   # 片方（shorts）を取り込み済み。残り（main）だけ待つ

Drive のルート（マイドライブ直下）と ep{NNN} フォルダの両方を見て、
ep{NNN}_opening_main*.mp4 と ep{NNN}_opening_shorts*.mp4 の到着
（サイズが2回続けて同じ＝同期の書き込みが終わったこと）を判定する。

終了コード:
  0 = 待っている役割がすべて到着（OPENING_ARRIVED と各パスを表示）
  2 = 片方だけ到着（OPENING_PARTIAL と、届いた役割のパス・まだの役割を表示）。
      セッションは届いた方を取り込み、もう片方は Muse の報告（生成失敗など）で扱いを決める。
      引き続き残りを待つときは --have <届いた役割> を付けて起動し直す
  3 = 時間切れ（届いた役割があれば、その一覧も表示）
  1 = 引数・フォルダの誤り

背景:
- 2026-12-07・ep132: 以前は手順書に zsh の until ループを書いていたが、zsh ではマッチしない
  グロブがエラー（nomatch）になり、ルートにファイルが届いても判定が常に偽になり、約35分気づかなかった。
  シェルに依存しないよう Python の glob で判定する。
- 2026-12-10・ep135: 2本そろうまで「到着」としない作りだったため、本編用が生成できず Shorts 用だけ
  届いた回で到着を検知できず、Shorts を冒頭動画なしで作って作り直しになった。片方だけの到着でも
  exit 2 で知らせるようにした（ユーザー承認）。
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
PARTIAL_GRACE_SEC = 120   # 片方が落ち着いてから、もう片方を待つ猶予（ほぼ同時に届く通常の回で exit 2 にしないため）


def find(ep: str, role: str) -> list:
    hits = []
    for base in (DRIVE_ROOT, os.path.join(SC_DIR, ep)):
        hits += glob.glob(os.path.join(glob.escape(base), f"{ep}_opening_{role}*.mp4"))
    return sorted(hits)


def snapshot(ep: str, roles) -> dict:
    """役割ごとに、見つかったファイルとサイズ（見つからない役割は入れない）。"""
    snap = {}
    for role in roles:
        hits = find(ep, role)
        if hits:
            snap[role] = tuple((p, os.path.getsize(p)) for p in hits)
    return snap


def show(snap: dict, roles):
    for role in roles:
        for p, size in snap.get(role, ()):
            print(f"  {role}: {p} ({size} bytes)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", required=True)
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--timeout-min", type=int, default=180)
    ap.add_argument("--have", choices=ROLES, action="append", default=[],
                    help="取り込み済みの役割（待たない）。exit 2 のあと残りを待つときに使う")
    a = ap.parse_args()

    if not os.path.isdir(SC_DIR):
        print(f"Drive の同期フォルダが見つかりません: {SC_DIR}")
        sys.exit(1)
    wait_roles = [r for r in ROLES if r not in a.have]
    if not wait_roles:
        print("待つ役割がありません（--have で両方を指定しています）")
        sys.exit(1)

    deadline = time.time() + a.timeout_min * 60
    prev = None
    stable_since = None   # 届いている役割の組がこのサイズで落ち着いた時刻
    while time.time() < deadline:
        cur = snapshot(a.episode, wait_roles)
        if cur and cur == prev:
            if len(cur) == len(wait_roles):
                print("OPENING_ARRIVED")
                show(cur, wait_roles)
                sys.exit(0)
            stable_since = stable_since or time.time()
            if time.time() - stable_since >= PARTIAL_GRACE_SEC:
                missing = [r for r in wait_roles if r not in cur]
                print("OPENING_PARTIAL")
                show(cur, wait_roles)
                print(f"  まだ: {', '.join(missing)}（Muse の報告で扱いを確かめる。待つなら --have "
                      f"{' --have '.join(cur)} を付けて起動し直す）")
                sys.exit(2)
        else:
            stable_since = None
        prev = cur
        time.sleep(a.interval if not cur else 15)
    last = snapshot(a.episode, wait_roles)
    print(f"TIMEOUT: {a.timeout_min}分待っても {a.episode} の冒頭動画（{', '.join(wait_roles)}）がそろいませんでした")
    if last:
        print("  届いているもの:")
        show(last, wait_roles)
    sys.exit(3)


if __name__ == "__main__":
    main()
