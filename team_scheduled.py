#!/usr/bin/env python3
"""月次評価（編集長のアナリティクス）を、毎週月曜に iMac で自動実行する。

samurai-chronicles / kagaku-life / lamp-whisper の3リポジトリで同じファイルを使う（中身をそろえること）。
毎週月曜に launchd が3リポジトリの `run` を起動し、各リポジトリは team/schedule.json を見て
「今日が自分の評価日（第N月曜）で、前月分がまだ」のときだけ、Claude Code を非対話（claude -p）で動かして
月次のアナリティクスのコマンドを最後まで実行させる。それ以外の月曜は何もしない。

  python3 team_scheduled.py install     # iMac で1回だけ。launchd に毎週月曜 08:07 の起動を登録する
  python3 team_scheduled.py uninstall   # 登録を外す
  python3 team_scheduled.py check       # 前提（claude・ドライブ・トークン）を確かめる
  python3 team_scheduled.py run [--force] [--dry-run]   # launchd が呼ぶ。--force は、評価日（第N月曜）が当日または過ぎていて前月分が未実施の評価だけ実行（評価日前は実行しない）
  python3 team_scheduled.py slack-test  # Slack への投稿を試す
  python3 team_scheduled.py weekly      # 週次の代理指標（SC のみ）: レポート取得 → sc_proxy_metrics.py。run の中でも毎週月曜に実行される。失敗は #cc-reports へ

ログ: ~/Library/Logs/claude-team/{リポジトリ名}-{日時}-{コマンド}.log
結果: 通知センターに通知し、Slack に報告を投稿し（Incoming Webhook。URL は下の SLACK_WEBHOOK_FILES）、
      ~/Library/Logs/claude-team/{リポジトリ名}-runs.jsonl に記録する。
"""
import argparse
import json
import os
import plistlib
import shutil
import socket
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Drive の同期フォルダ名（GoogleDrive-<アカウント>）。アドレスを直書きせず探す（2026-12-21〜。3リポジトリ共通のため sc_paths には頼らない）
GDRIVE_DIRNAME = next((d.name for d in sorted((Path.home() / "Library" / "CloudStorage").glob("GoogleDrive-*"))
                       if (d / "マイドライブ").is_dir()), "GoogleDrive-NOT-FOUND")

ROOT = Path(__file__).resolve().parent
REPO = ROOT.name
TEAM_DIR = ROOT / "team"
SCHEDULE = TEAM_DIR / "schedule.json"
EVALUATIONS = TEAM_DIR / "evaluations"
LOG_DIR = Path.home() / "Library" / "Logs" / "claude-team"
RUNS_LOG = LOG_DIR / f"{REPO}-runs.jsonl"   # リポジトリの外に置く（未コミットの変更を残して次回の git pull を止めないため）
AGENT_LABEL = f"com.naru.team-analytics.{REPO}"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
JST = timezone(timedelta(hours=9))
TEAM_START = "2026-10"          # 担当者制を始めた月。これより前の月は評価しない

RUN_HOST = "naru-iMac.local"      # 二重に走らないよう、iMac だけで動かす
RUN_HOUR, RUN_MINUTE = 8, 7       # 毎週月曜 08:07 JST（Mac が眠っていれば起きたときに走る）
TIMEOUT_SEC = 3 * 60 * 60         # ブラウザの再認証待ちなどで止まったときの上限
MODEL = "sonnet"                  # メイン（進行担当）。解釈と評価は編集長（Opus のサブエージェント）が行う
ALLOWED_TOOLS = "Bash,Read,Edit,Write,Glob,Grep,Agent,WebFetch,WebSearch"
# Slack の Incoming Webhook の URL を1行だけ書いたファイル（リポジトリには置かない）。リポジトリ別のファイルがあれば優先する
SLACK_WEBHOOK_FILES = [f"~/.claude/secrets/slack_webhook_team_reports_{REPO}.txt", "~/.claude/secrets/slack_webhook_team_reports.txt"]
NEEDS = {  # check で存在を確かめるファイル（無くても run は止めない）
    "samurai-chronicles": ["~/.claude/secrets/yt_token_sc_reporting.json", "~/.claude/secrets/yt_token_sc.json",
                           "~/.claude/secrets/yt_token_learn_reporting.json", "~/.claude/secrets/yt_token_learn.json",
                           f"~/Library/CloudStorage/{GDRIVE_DIRNAME}/マイドライブ/samurai-chronicles/analytics/raw"],
    "kagaku-life": ["~/.claude/secrets/yt_token_kl_reporting.json", "~/.claude/secrets/yt_token_kl.json",
                    f"~/Library/CloudStorage/{GDRIVE_DIRNAME}/マイドライブ/Kagaku-Life/analytics/raw"],
    "lamp-whisper": ["~/.claude/secrets/yt_token_lw_reporting.json", "~/.claude/secrets/yt_comment_token.json",
                     f"~/Library/CloudStorage/{GDRIVE_DIRNAME}/マイドライブ/Lanps-Whisper/analytics/raw"],
}

PROMPT = """あなたは {team} の進行担当です。今日は{name}の月次評価の日で、これは自動実行です（ユーザーはその場にいません）。
`.claude/commands/{command}.md` を読み、その手順どおりに {month} 分の月次評価（アナリティクス → 編集長による解釈と担当の評価 →
改善アクション → ノートへの書き出し）を最後まで行ってください。自動実行なので、次を守ること:

- ユーザーの承認が要る変更（CLAUDE.md・手順書・担当の定義・名簿・制作ルールの設定ファイル）は反映しない。
  評価ファイルの「ユーザーの承認が要る提案」に残す（承認の段階は、ユーザーが後で行う）
- 編集長が自分で変えてよいもの（team/evaluations/・team/notebooks/・team/scorecards.jsonl・team/actions.jsonl）は書いてよい
- トークンの失効などでブラウザでの再認証が必要になったら、その処理は待たずに止め、何をすれば続けられるかを報告に書く
  （取れたデータだけで評価を続けられるなら続け、評価ファイルに「データ不足」と明記する）
- 最後に、変更をコミットしてプッシュする（今のブランチ。CLAUDE.md のマシン判定どおり hostname を確かめる）
- 最後の出力は、結果の要約を日本語で3〜8行（評価ファイルのパス、担当ごとの総合評価、新しい改善アクションの数、ユーザーの承認が要る提案の数、止まった処理があればその理由）
"""


def now() -> datetime:
    return datetime.now(JST)


def nth_monday(year: int, month: int, n: int):
    first = datetime(year, month, 1, tzinfo=JST)
    return (first + timedelta(days=(7 - first.weekday()) % 7 + 7 * (n - 1))).date()


def team_name() -> str:
    for line in (TEAM_DIR / "coordinator.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("team:"):
            return line.split(":", 1)[1].strip()
    return REPO


def notify(title: str, message: str) -> None:
    script = f'display notification {json.dumps(message)} with title {json.dumps(title)} sound name "Glass"'
    subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


def slack_webhook() -> str:
    if os.environ.get("TEAM_SLACK_WEBHOOK"):
        return os.environ["TEAM_SLACK_WEBHOOK"].strip()
    for f in SLACK_WEBHOOK_FILES:
        path = Path(os.path.expanduser(f))
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
    return ""


def post_slack(text: str, url: str = "") -> bool:
    """Slack に投稿する。URL が無い・失敗したときは False（自動実行は止めない）。url を省くと月次評価の投稿先。"""
    url = url or slack_webhook()
    if not url:
        return False
    body = json.dumps({"text": text[:39000]}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.status == 200
    except Exception as exc:
        print(f"Slack への投稿に失敗: {exc}", file=sys.stderr)
        return False


def post_weekly_alert(text: str) -> bool:
    """週次の代理指標の失敗通知は #cc-reports へ送る（2026-11-30、案件 2026-11-30-017。ユーザー決定）。
    月次評価の投稿先は変えない。#cc-reports の URL が取れない・送れないときは、通知を失わないよう月次評価の投稿先へ送る。"""
    try:
        from sc_report import _slack_webhook as cc_reports_webhook  # アップロード失敗通知と同じ向き先
        url = cc_reports_webhook()
    except Exception as exc:  # noqa: BLE001
        print(f"#cc-reports の Webhook を取得できません: {exc}", file=sys.stderr)
        url = ""
    if url and post_slack(text, url):
        return True
    return post_slack(text + "\n（#cc-reports に送れなかったため、こちらに投稿しました）")


def section(markdown: str, title: str) -> str:
    """評価ファイルから「## {title}」の節の本文を取り出す。"""
    lines, out, inside = markdown.splitlines(), [], False
    for line in lines:
        if line.startswith("## "):
            if inside:
                break
            inside = line[3:].strip().startswith(title)
            continue
        if inside:
            out.append(line)
    return "\n".join(out).strip()


def _cells(line: str) -> list:
    return [c.strip().replace("**", "") for c in line.strip().strip("|").split("|")]


def _table_rows(block: list) -> list:
    """Markdown の表（区切り行を除く）を、セルのリストの並びにする。"""
    return [_cells(l) for l in block if not set(l.replace("|", "").strip()) <= set("-: ")]


def _bullets_from_table(block: list) -> list:
    """表を「• 行見出し: 列名 値 ／ 列名 値」の箇条書きにする（Slack では表が崩れるため）。"""
    rows = _table_rows(block)
    if len(rows) < 2:
        return []
    head, out = [re.sub(r"（.*?）", "", h).replace("・測定済み", "") for h in rows[0]], []
    for r in rows[1:]:
        pairs = [f"{h} {v}" if h else v for h, v in zip(head[1:], r[1:]) if v not in ("-", "—", "")]
        out.append(f"• *{r[0]}*" + (": " + " ／ ".join(pairs) if pairs else ""))
    return out


def _mrkdwn(text: str) -> str:
    return text.replace("**", "*").strip()


def _split_blocks(body: str) -> list:
    """節の本文を、見出し（###）・表・その他の行に分ける。"""
    blocks, table = [], []
    for line in body.splitlines():
        if line.lstrip().startswith("|"):
            table.append(line)
            continue
        if table:
            blocks.append(("table", table))
            table = []
        blocks.append(("h" if line.startswith("### ") else "line", line))
    if table:
        blocks.append(("table", table))
    return blocks


def summarize_goals(body: str) -> str:
    """「チームの目標」: 見出し・表・「伸ばした回／落とした回」の行だけ残す。"""
    out = []
    for kind, v in _split_blocks(body):
        if kind == "h":
            out += ["", f"*{v[4:].strip()}*"]
        elif kind == "table":
            out += _bullets_from_table(v)
        elif v.lstrip("- ").startswith(("伸ばした回", "落とした回")):
            out.append("• " + _mrkdwn(v.lstrip("- ")))
    return "\n".join(out).strip()


def summarize_scores(body: str) -> str:
    """「担当ごとの評価」: 表の部分だけ（担当ごとの詳細は評価ファイルで読む）。"""
    top = body.split("\n### ", 1)[0]
    rows = []
    for kind, v in _split_blocks(top):
        if kind == "table":
            rows = _table_rows(v)
    out = []
    for r in rows[1:]:
        if len(r) >= 6:
            name = r[0].replace("LWチーム ", "").split("（")[0]
            out.append(f"• *{name}*  総合 {r[4]} — {r[5]}")
    return "\n".join(out)


def summarize_actions(body: str) -> str:
    """新しい改善アクションを、担当の詳細（### 担当）から「ID ／ 担当 ／ やること」の1行ずつにする。"""
    out = []
    for chunk in body.split("\n### ")[1:]:
        who = chunk.splitlines()[0].replace("LWチーム ", "").split("（")[0]
        for line in chunk.splitlines():
            if "新しい改善アクション:" in line and "なし" not in line.split("新しい改善アクション:", 1)[1][:4]:
                text = line.split("新しい改善アクション:", 1)[1].strip().split(" ／ ", 1)[0]
                out.append(f"• *{who}* {text}")
    return "\n".join(out)


def summarize_proposals(body: str) -> str:
    """「ユーザーの承認が要る提案」: 番号つきの見出し（太字の部分）だけ。"""
    out = []
    for line in body.splitlines():
        m = re.match(r"^(\d+)\.\s+\*\*(.+?)\*\*", line)
        if m:
            out.append(f"{m.group(1)}. {m.group(2)}")
    return "\n".join(out)


def file_url(rel: str) -> str:
    remote = run_cmd(["git", "remote", "get-url", "origin"]).stdout.strip()
    branch = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() or "main"
    if remote.startswith("git@github.com:"):
        remote = "https://github.com/" + remote.split(":", 1)[1]
    remote = remote.removesuffix(".git")
    return f"{remote}/blob/{branch}/{rel}" if "github.com" in remote else rel


def build_report(e: dict, result: str, out: str, log: Path) -> str:
    head = "✅ 完了" if result == "done" else "⚠️ 未完了"
    lines = [f"*{team_name()}｜{e['name']} 月次評価（{e['month']} 分）* {head}"]
    if result != "done":
        tail = [l for l in out.strip().splitlines() if l.strip()][-8:]
        if tail:
            lines += ["", "*要約*", *tail]
    rel = f"team/evaluations/{e['file'].format(month=e['month'])}"
    path = ROOT / rel
    if path.exists():
        md = path.read_text(encoding="utf-8")
        found, scores = False, section(md, "担当ごとの評価")
        for title, text in [
            ("チームの目標", summarize_goals(section(md, "チームの目標"))),
            ("担当ごとの評価", summarize_scores(scores)),
            ("新しい改善アクション", summarize_actions(scores)),
            ("承認が要る提案", summarize_proposals(section(md, "ユーザーの承認が要る提案"))),
        ]:
            if text:
                lines += ["", f"━━━ *{title}* ━━━", text]
                found = True
        if not found:  # 評価ファイルの書き方が想定と違うときは、先頭を行の区切りで切って載せる
            lines += ["", _mrkdwn(md[:2500].rsplit("\n", 1)[0])]
        lines += ["", f"詳しくは評価ファイル: {file_url(rel)}"]
    if result != "done":
        lines += ["", f"ログ（iMac）: {log}", "直したら iMac で `python3 team_scheduled.py run --force` を実行してください。"]
    lines += ["", "承認が要る提案は自動では反映していません。会話を開いて確認してください。"]
    return "\n".join(lines)


def record(row: dict) -> None:
    with RUNS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now().isoformat(timespec="seconds"), **row}, ensure_ascii=False) + "\n")


def run_cmd(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, **kw)


def due_evaluations(force: bool) -> list:
    today = now().date()
    prev = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    out = []
    if prev < TEAM_START:
        return out
    for e in json.loads(SCHEDULE.read_text(encoding="utf-8")).get("evaluations", []):
        if (EVALUATIONS / e["file"].format(month=prev)).exists():
            continue
        due_day = nth_monday(today.year, today.month, int(e["nth_monday"]))
        if force:
            # --force でも、第N月曜がまだ来ていない評価は実行しない（当日・過ぎた分のみ）
            if today < due_day:
                print(f"{e['name']}は第{e['nth_monday']}月曜（{due_day.month}/{due_day.day}）のため対象外")
                continue
            out.append({**e, "month": prev})
        elif today == due_day:
            out.append({**e, "month": prev})
    return out


def _run_step(argv: list, tries: int = 3, wait: int = 30) -> tuple:
    """週次の取得ステップを実行する。Drive の CSV 読み取りで一時的に出る OSError 11（Resource deadlock avoided）などに備え、
    間を置いて再試行する。(成功か, 最後の出力の末尾) を返す。"""
    last = ""
    for i in range(tries):
        try:
            res = run_cmd(argv, timeout=1800)
            last = ((res.stdout or "") + (res.stderr or "")).strip()
            if res.returncode == 0:
                return True, last
        except subprocess.TimeoutExpired:
            last = "30分で打ち切り"
        if i < tries - 1:
            time.sleep(wait)
    return False, last[-600:]


def weekly_proxy_metrics() -> bool:
    """週次の視聴者フィードバック 段階0（案件 2026-11-30-017）: レポート取得 → sc_proxy_metrics.py。
    samurai-chronicles だけで動く。失敗・取得の遅れは #cc-reports へ知らせる（post_weekly_alert）。
    取得に失敗しても、月次評価など他の処理は止めない。"""
    if REPO != "samurai-chronicles":
        return True
    problems = []
    py = sys.executable
    ok, out = _run_step([py, "sc_yt_download_reports.py"])
    if not ok and py != "/usr/bin/python3":  # Homebrew の python に Google 系ライブラリが無い場合の代替
        ok, out = _run_step(["/usr/bin/python3", "sc_yt_download_reports.py"], tries=1)
    if not ok:
        problems.append(f"レポート取得（sc_yt_download_reports.py）に失敗:\n{out}")
    # 取得の健全性: 日次レポートの最新日が遅れていないか（10月の取得停止を1週で検知するため）
    try:
        raw = Path.home() / f"Library/CloudStorage/{GDRIVE_DIRNAME}/マイドライブ/samurai-chronicles/analytics/raw/channel_reach_basic_a1"
        newest = max(p.stem for p in raw.glob("*.csv"))
        lag = (now().date() - datetime.strptime(newest, "%Y-%m-%d").date()).days
        if lag > 4:
            problems.append(f"日次レポートの最新日が {newest}（{lag}日前）。取得が止まっている可能性があります")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"日次レポートの最新日を確認できません: {exc}")
    ok2, out2 = _run_step([py, "sc_proxy_metrics.py"])
    if not ok2:
        problems.append(f"代理指標の集計（sc_proxy_metrics.py）に失敗:\n{out2}")
    else:
        m = re.search(r"記録: (\d+)行", out2)
        if m and int(m.group(1)) == 0:
            problems.append("代理指標の集計が0行でした（窓がそろう公開回が無い、またはデータ欠損）")
        run_cmd(["git", "add", "team/proxy_metrics.jsonl"])
        if run_cmd(["git", "diff", "--cached", "--quiet", "--", "team/proxy_metrics.jsonl"]).returncode != 0:
            run_cmd(["git", "commit", "-m", "team: 週次の代理指標を更新（自動）", "--", "team/proxy_metrics.jsonl"])
            run_cmd(["git", "push"])
    if problems:
        msg = "\n".join(problems)
        record({"repo": REPO, "result": "weekly_proxy_error", "message": msg[:500]})
        notify(f"{REPO} 週次の代理指標", "取得または集計に失敗しました")
        post_weekly_alert(f"⚠️ *{team_name()}｜週次の代理指標（段階0）* 取得・集計に問題がありました\n{msg}\n"
                          "直したら iMac で `python3 team_scheduled.py weekly` を実行してください。")
        return False
    record({"repo": REPO, "result": "weekly_proxy_ok", "message": out2[-200:]})
    return True


WEEKLY_STATE = Path(__file__).resolve().parent / "team" / "weekly_state.json"
WEEKLY_STATE_DEFAULT = {
    "stage": 1,
    "stage1_start": "2026-11-30",
    "observe_weeks": 4,
    "active_change": None,  # 段階2以降: {"hypothesis","metric","judge_date","revert_if"}
}


def _median(xs: list) -> float:
    xs = sorted(xs)
    n = len(xs)
    return 0.0 if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def _bundle(rows: list) -> dict:
    imp = [r["impressions"] for r in rows]
    tot = sum(imp)
    ctr = sum(r["ctr_pct"] * r["impressions"] for r in rows) / tot if tot else 0.0
    ne = sum(r["engaged_views"] * (1 - (r.get("subscriber_engaged_ratio") or 0)) for r in rows)
    return {"n": len(rows), "imp_med": _median(imp), "ctr": ctr, "ne": ne}


def _delta(new: float, old: float) -> str:
    return "n/a" if not old else f"{(new - old) / old * 100:+.0f}%"


def build_weekly_report() -> str:
    """週次フィードバックレポート（案件 2026-11-30-018）。7日値の束ね比較: 直近6本 対 その前12本（本編のみ）。"""
    path = Path(__file__).resolve().parent / "team" / "proxy_metrics.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    state = dict(WEEKLY_STATE_DEFAULT)
    if WEEKLY_STATE.exists():
        state.update(json.loads(WEEKLY_STATE.read_text(encoding="utf-8")))
    d7 = sorted((r for r in rows if r.get("window_days") == 7), key=lambda r: (r["start"], r["episode"]))
    d3 = {r["episode"]: r for r in rows if r.get("window_days") == 3}
    recent, prev = d7[-6:], d7[-18:-6]
    L = [f"📊 *{team_name()}｜週次フィードバックレポート*（{now().strftime('%Y-%m-%d')}）"]
    # 運用段階
    if state["stage"] <= 1:
        start = datetime.strptime(state["stage1_start"], "%Y-%m-%d").date()
        wk = (now().date() - start).days // 7 + 1
        L.append(f"*段階1（観察のみ・{min(wk, state['observe_weeks'])}/{state['observe_weeks']}週目）*: 変更なし（観察期間）")
    else:
        ch = state.get("active_change")
        if ch:
            L.append(f"*段階{state['stage']}｜走っている変更*\n・仮説: {ch.get('hypothesis')}\n・狙う指標: {ch.get('metric')}\n"
                     f"・判定日: {ch.get('judge_date')}\n・戻す条件: {ch.get('revert_if')}")
        else:
            L.append(f"*段階{state['stage']}*: 走っている変更なし")
    # 束ね比較
    if len(recent) < 6 or len(prev) < 6:
        L.append(f"7日値がそろった本編は {len(d7)} 本（比較には直近6本＋その前6本以上が必要。前は最大12本）。比較は保留。")
    else:
        a, b = _bundle(recent), _bundle(prev)
        L.append(f"*本編 7日値の束ね比較*（直近{a['n']}本 {recent[0]['episode']}〜{recent[-1]['episode']} 対 その前{b['n']}本）")
        L.append(f"・インプレッション中央値: {a['imp_med']:.0f} 対 {b['imp_med']:.0f}（{_delta(a['imp_med'], b['imp_med'])}）")
        L.append(f"・CTR（クリック加重）: {a['ctr']:.2f}% 対 {b['ctr']:.2f}%（{_delta(a['ctr'], b['ctr'])}）")
        ane, bne = a["ne"] / a["n"], b["ne"] / b["n"]
        L.append(f"・非登録者の engaged（1本あたり）: {ane:.1f} 対 {bne:.1f}（{_delta(ane, bne)}）")
        L.append("_6本は小標本。数値の方向だけを見て、1回の差で施策を変えない。_")
    # 3日値の警報（事故検知）: 3日値がそろった最新3本を、その前15本の3日値の中央値と比べる。
    # 7日値がまだ無い新しい回を拾うため、7日値の並びではなく3日値の並びで選ぶ（2026-11-30 セッションで修正）。
    # 閾値（インプレッション30%未満・CTR半分未満）は過去72本で約7%が該当する水準。
    # CTR はインプレッションが基準の1.5倍を超える回では薄まるのが普通なので、その回は CTR の警報を出さない（ep078・ep105 型の誤報を除く）。
    d3s = sorted(d3.values(), key=lambda r: (r["start"], r["episode"]))
    base = d3s[-18:-3]
    alerts = []
    if len(base) >= 5:
        bi, bc = _median([r["impressions"] for r in base]), _median([r["ctr_pct"] or 0 for r in base])
        for r in d3s[-3:]:
            if bi and r["impressions"] < bi * 0.3:
                alerts.append(f"{r['episode']}: 3日のインプレッション {r['impressions']}（基準中央値 {bi:.0f} の30%未満）→ 公開設定・関連動画・再生リストの未設定を疑う")
            if bc and r["ctr_pct"] is not None and r["ctr_pct"] < bc * 0.5 and r["impressions"] <= bi * 1.5:
                alerts.append(f"{r['episode']}: 3日のCTR {r['ctr_pct']}%（基準中央値 {bc:.2f}% の半分未満）→ サムネイル・タイトルの不備を疑う")
    checked = "・".join(r["episode"] for r in d3s[-3:]) if len(base) >= 5 else ""
    L.append(f"*3日値の警報*（{checked or '基準不足'}）: " + ("なし" if not alerts else "\n" + "\n".join("・" + x for x in alerts)))
    L.append("*学習版*: 監視のみ（代理指標が未整備のため今週は集計なし。方向判断はしない）")
    return "\n".join(L)


def weekly_report() -> bool:
    """週次レポートを #samurai-chronicles（既存の Webhook）へ毎週投稿する。失敗しても週次処理は止めない。
    失敗の通知は #cc-reports（post_weekly_alert）。"""
    if REPO != "samurai-chronicles":
        return True
    try:
        text = build_weekly_report()
        if post_slack(text):
            record({"repo": REPO, "result": "weekly_report_ok", "message": text[:200]})
            return True
        raise RuntimeError("Slack への投稿に失敗（Webhook 未設定または送信エラー）")
    except Exception as exc:  # noqa: BLE001
        record({"repo": REPO, "result": "weekly_report_error", "message": str(exc)[:500]})
        post_weekly_alert(f"⚠️ *{team_name()}｜週次フィードバックレポート* の投稿に失敗: {exc}")
        return False


def cmd_weekly(_args) -> None:
    ok = weekly_proxy_metrics()
    weekly_report()  # 取得に問題があっても、手元のデータでレポートを出す
    sys.exit(0 if ok else 1)


def cmd_run(args) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if socket.gethostname() != RUN_HOST and not args.any_host:
        print(f"{RUN_HOST} 以外では実行しない（二重実行を防ぐため）。--any-host で上書きできる")
        return
    pull = run_cmd(["git", "pull", "--rebase", "--autostash"])
    if pull.returncode != 0:
        msg = f"git pull に失敗したので月次評価を始めませんでした: {pull.stderr.strip()[:200]}"
        record({"repo": REPO, "result": "error", "message": msg})
        notify(f"{REPO} 月次評価", msg)
        post_slack(f"⚠️ *{REPO} 月次評価*\n{msg}")
        sys.exit(1)
    if not args.dry_run:
        try:
            weekly_proxy_metrics()  # 毎週月曜。失敗は内部で Slack に知らせ、月次評価は止めない
            weekly_report()  # 週次レポートを #samurai-chronicles へ（失敗しても止めない）
        except Exception as exc:  # noqa: BLE001
            post_weekly_alert(f"⚠️ *{REPO} 週次の代理指標* 想定外のエラー: {exc}")
    todo = due_evaluations(args.force)
    if not todo:
        print("今日は評価日ではないか、前月分はもう済んでいる")
        return
    claude = shutil.which("claude") or os.environ.get("CLAUDE_BIN", "")
    if not claude:
        msg = "claude コマンドが見つからないので月次評価を始めませんでした（install をやり直してください）"
        record({"repo": REPO, "result": "error", "message": msg})
        notify(f"{REPO} 月次評価", msg)
        post_slack(f"⚠️ *{REPO} 月次評価*\n{msg}")
        sys.exit(1)
    for e in todo:
        prompt = PROMPT.format(team=team_name(), name=e["name"], command=e["command"].lstrip("/"), month=e["month"])
        log = LOG_DIR / f"{REPO}-{now():%Y%m%d-%H%M}-{e['command'].lstrip('/')}.log"
        cmd = [claude, "-p", prompt, "--model", MODEL, "--allowedTools", ALLOWED_TOOLS]
        if args.dry_run:
            print(f"[dry-run] {e['name']}（{e['month']} 分）: {' '.join(cmd[:2])} ... > {log}")
            continue
        try:
            res = run_cmd(cmd, timeout=TIMEOUT_SEC)
            out, ok = res.stdout, res.returncode == 0
        except subprocess.TimeoutExpired as exc:
            out, ok = (exc.stdout or "") if isinstance(exc.stdout, str) else "", False
            out += f"\n（{TIMEOUT_SEC // 3600} 時間で打ち切りました。ブラウザの再認証待ちで止まった可能性があります）"
        log.write_text(out, encoding="utf-8")
        done = (EVALUATIONS / e["file"].format(month=e["month"])).exists()
        result = "done" if ok and done else "incomplete"
        summary = out.strip().splitlines()[-1] if out.strip() else "出力なし"
        slack_ok = post_slack(build_report(e, result, out, log))
        record({"repo": REPO, "evaluation": e["name"], "month": e["month"], "result": result, "log": str(log),
                "slack": slack_ok})
        notify(f"{e['name']} 月次評価（{e['month']} 分）",
               ("完了: " if result == "done" else "未完了（ログを確認）: ") + summary[:120])


def cmd_check(_args) -> None:
    ok = True
    print(f"マシン: {socket.gethostname()}（実行するのは {RUN_HOST}）")
    claude = shutil.which("claude")
    print(f"claude: {claude or '見つからない'}")
    ok &= bool(claude)
    for item in NEEDS.get(REPO, []):
        path = Path(os.path.expanduser(item))
        try:
            exists = path.exists() and (not path.is_dir() or any(True for _ in path.iterdir()))
        except PermissionError:
            exists = False
        print(f"{'OK ' if exists else 'NG '} {item}")
        ok &= exists
    print(f"launchd: {'登録済み' if PLIST.exists() else '未登録'}（{PLIST}）")
    print(f"Slack: {'設定済み' if slack_webhook() else '未設定（報告は投稿されない。' + SLACK_WEBHOOK_FILES[-1] + ' に Webhook の URL を書く）'}")
    for e in json.loads(SCHEDULE.read_text(encoding="utf-8")).get("evaluations", []):
        today = now().date()
        day = nth_monday(today.year, today.month, int(e["nth_monday"]))
        if day < today:
            nm = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
            day = nth_monday(nm.year, nm.month, int(e["nth_monday"]))
        print(f"次の評価: {e['name']} {day}（{e['command']}）")
    print("前提はそろっている" if ok else "NG の項目を直してください（ドライブが NG なら、team/TEAM.md「自動実行」の「フルディスクアクセス」を確認）")


def cmd_slack_test(_args) -> None:
    if not slack_webhook():
        print(f"未設定です。{SLACK_WEBHOOK_FILES[-1]} に Incoming Webhook の URL を1行で書いてください", file=sys.stderr)
        sys.exit(1)
    ok = post_slack(f"🧪 *{team_name()}* の月次評価の報告は、このチャンネルに投稿されます（テスト）。")
    print("投稿しました" if ok else "投稿に失敗しました（URL を確かめてください）")


def cmd_install(_args) -> None:
    claude = shutil.which("claude")
    if not claude:
        print("エラー: claude コマンドが見つかりません。ターミナルで `which claude` を確かめてください", file=sys.stderr)
        sys.exit(1)
    path_env = os.pathsep.join(dict.fromkeys([str(Path(claude).parent), "/opt/homebrew/bin", "/usr/local/bin",
                                               "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": AGENT_LABEL,
        "ProgramArguments": [sys.executable, str(ROOT / "team_scheduled.py"), "run"],
        "WorkingDirectory": str(ROOT),
        "StartCalendarInterval": {"Weekday": 1, "Hour": RUN_HOUR, "Minute": RUN_MINUTE},
        "EnvironmentVariables": {"PATH": path_env, "CLAUDE_BIN": claude, "HOME": str(Path.home())},
        "StandardOutPath": str(LOG_DIR / f"{REPO}-launchd.log"),
        "StandardErrorPath": str(LOG_DIR / f"{REPO}-launchd.log"),
    }
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["launchctl", "unload", str(PLIST)], capture_output=True)
    PLIST.write_bytes(plistlib.dumps(plist))
    res = subprocess.run(["launchctl", "load", str(PLIST)], capture_output=True, text=True)
    if res.returncode != 0:
        print(f"エラー: launchctl load に失敗しました: {res.stderr}", file=sys.stderr)
        sys.exit(1)
    print(f"登録しました: 毎週月曜 {RUN_HOUR:02d}:{RUN_MINUTE:02d}（{PLIST}）。python: {sys.executable}")


def cmd_uninstall(_args) -> None:
    subprocess.run(["launchctl", "unload", str(PLIST)], capture_output=True)
    if PLIST.exists():
        PLIST.unlink()
    print("登録を外しました")


def main() -> None:
    p = argparse.ArgumentParser(description="月次評価の自動実行（毎週月曜、iMac）")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--force", action="store_true", help="評価日（第N月曜）が当日または過ぎていて、前月分が未実施の評価を実行する（評価日前は対象外）")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--any-host", action="store_true")
    r.set_defaults(func=cmd_run)
    sub.add_parser("weekly").set_defaults(func=cmd_weekly)
    sub.add_parser("check").set_defaults(func=cmd_check)
    sub.add_parser("install").set_defaults(func=cmd_install)
    sub.add_parser("slack-test").set_defaults(func=cmd_slack_test)
    sub.add_parser("uninstall").set_defaults(func=cmd_uninstall)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
