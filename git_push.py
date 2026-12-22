"""git push の共通処理（sc_sns_up.py で使う。lamp-whisper の git_push.py と同じ実装）。"""
import os
import subprocess
from pathlib import Path


def push_with_retry(repo: Path, autostash: bool = True) -> tuple[bool, str]:
    """git push。リモートが先に進んでいて拒否されたときだけ、取り込んで1回送り直す。

    無人実行（調査用フォルダ）が制作中に先に push することがあるため（2026-12-22、lamp-whisper LW122）。
    autostash=True は、未コミットの変更を退避してから取り込み、あとで戻す（人が見ている作業用）。
    定期実行からは autostash=False で呼ぶ。作業中のファイルを裏で動かさないため、
    未コミットの変更があるときは取り込まずに失敗を返す（コミットは残り、次の push で送られる）。
    戻り値は (成功したか, 失敗の理由)。
    """
    def g(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=True, env={**os.environ, "LC_ALL": "C"})

    def rebasing() -> bool:
        paths = g("rev-parse", "--path-format=absolute", "--git-path", "rebase-merge",
                  "--git-path", "rebase-apply").stdout.split("\n")
        return any(p and Path(p).exists() for p in paths)

    push = g("push")
    if push.returncode == 0:
        return True, ""
    # 認証切れ・通信エラーなどは、取り込んでも直らないので送り直さない
    if "[rejected]" not in push.stderr or rebasing():
        return False, push.stderr.strip()

    print("  リモートが先に進んでいるため、取り込んで送り直します")
    pull = g("pull", "--rebase", "--autostash" if autostash else "--no-autostash")
    if pull.returncode != 0:
        if rebasing():
            g("rebase", "--abort")  # 競合したら取り込み前の状態に戻す（退避した変更も戻る）
        return False, f"取り込みに失敗: {(pull.stderr or pull.stdout).strip()}"
    if "autostash resulted in conflicts" in pull.stdout + pull.stderr:
        print("  警告: 未コミットの変更を戻すときに競合しました。変更は git stash に残っています（要確認）")

    push = g("push")
    return push.returncode == 0, push.stderr.strip()
