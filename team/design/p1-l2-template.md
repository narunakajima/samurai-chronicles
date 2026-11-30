# L2 基準の効き目点検（SC 月次評価テンプレート）

2026-11-30 制定（handoff 2026-11-30-015）。2026-11-30 に LW の正本（lamp-whisper の `team/design/p1-l2-template.md`）と突き合わせて改訂（Muse が反映）。
考え方は正本と共通で、担当・挿入位置・B 表の項目は SC の形（sc-manager の月次評価、`team/qa_limits.json` の項目名）に合わせた。

## 目的

QA の基準・上限・チェック項目（`team/qa_limits.json`、`team/qa_format.md`）が**実際に効いているか**を月に1回点検する。「基準を足しただけで、効いたかを見ていない」状態を防ぐ。

## 挿入位置と運用の決め

- 位置: `team/evaluations/{YYYY-MM}.md` の「改善アクションの判定（前回まで）」の次、「担当ごとの評価」の前。見出しは「基準の効き目点検（L2）」で固定。
- 作るのは編集長マーカス（sc-manager、月次評価と同じ担当）。本編は `/sc-analytics`（第2月曜）、学習版は `/learn-analytics`（第4月曜）で同じ様式を使う。
- **n<6 は判定しない**（既存の分析方針）。判定不能のときの提案は必ず「観察延長」。
- **緩める変更は提案止まり**: 上限を増やす・合格基準を下げる方向の変更は、評価の「ユーザーの承認が要る提案」に載せるだけで、`team/qa_limits.json` 等を書き換えない。承認後にだけ反映する。

## 貼り付け用の様式（そのまま使う）

```markdown
## 基準の効き目点検（L2）

対象期間: YYYY-MM-01〜YYYY-MM-末日 ／ 材料の取得日: YYYY-MM-DD

### A. 今月変えた基準
変更が無かった月は「該当なし（git log・team_log.py action/applied/audit で確認済み）」と1行書く。空表にしない。

| ID | 区分 | 内容（旧→新） | 変更日 | 出所（案件ID・コミット） | 決定者 | 対象の指標 | 変更前（n・値） | 変更後（n・値） | 効いたか | 提案 | 承認状況 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A1 | 上限／手順／プロンプト／規則 |  |  |  | 編集長／ユーザー | 品質: engaged 等。コスト: 再生成回数・費用 | n=、値 | n=、値 | 有効／無効／判定不能（n<6） | 継続／撤回／観察延長 | 提案中／承認済み／該当なし |

### B. 編集長決定値の固定点検（team/qa_limits.json）
数え方: `team/work_log.jsonl` の当月分を集計（`python3 team_log.py summary --month YYYY-MM`）。result が retry/fail の記録と retries を再生成として数える。上限到達・編集長 reset は `team/qa_state.json` の editor_resets も見る。

| 項目 | 設定の上限 | 当月の再生成回数（合計・最大/話） | 上限に達して止まった件数 | 編集長 reset 件数 | 兆候 | 提案 | 承認状況 |
|---|---|---|---|---|---|---|---|
| image_qa_attempts | 2 |  |  |  |  |  |  |
| api_call_retries | 3 |  |  |  |  |  |  |
| tts_takes | 5 |  |  |  |  |  |  |
| gen_talk_generate_tries | 2 |  |  |  |  |  |  |
| gen_talk_download_tries | 3 |  |  |  |  |  |  |
| thumbnail_auto_regenerate | 1 |  |  |  |  |  |  |
| claude_fix_after_auto_retry | 1 |  |  |  |  |  |  |
| question_gate_rebuild | 1 |  |  |  |  |  |  |
| bgm_partial_retry | 2 |  |  |  |  |  |  |

### この節からの「ユーザーの承認が要る提案」
（緩める変更・決定値の変更の提案だけをここに列挙。無ければ「なし」。承認前に qa_limits.json を書き換えない）
```

## 記入要領（判定の決め）

| 欄 | 決め |
|---|---|
| 効いたか | `有効｜無効｜判定不能（n<6）`。品質側（engaged・高評価率など）とコスト・時間側（`sc_cost.py summary` の費用、再生成回数）の**両方**を見る。緩めたら品質低下の有無、厳しくしたらコスト増の有無 |
| 兆候（B） | 厳しすぎ＝上限到達で止まった件が複数話に出る／reset の大半が「あと1回で直った」。緩すぎ＝上限まで使い切らず通っているのに品質側の悪化がある。それ以外は「問題なし」。**止まった件 <3 の月は「兆候」までで、提案は観察延長** |
| 提案 | 継続／撤回／観察延長（A）。B は上記。判定不能なら必ず観察延長 |
| 承認状況 | 提案中／承認済み（承認者・日付）／該当なし。緩める変更は「提案中」のまま月をまたいでよい |
| A の対象 | `team/qa_limits.json`・CLAUDE.md・`.claude/commands/`・`.claude/agents/` の変更。散文の記憶に頼らず、下の材料の取り方のコマンドで拾う |
| すり抜け | 基準を通ったのに後から指摘された件数は `team_log.py feedback` の source=user/viewer（severity 別）で数え、A・B の判定材料にする |
| 空振り | 同じ基準が3か月続けて発動0なら、外す・緩める候補として「ユーザーの承認が要る提案」に回す |

## 材料の取り方

- A: `git log --since=YYYY-MM-01 -p -- team/qa_limits.json CLAUDE.md .claude/commands/ .claude/agents/`、`python3 team_log.py action`／`applied`／`audit`
- B: `team/work_log.jsonl` の当月分を集計（`python3 team_log.py summary --month YYYY-MM`）。上限到達と reset は `team/qa_state.json` の editor_resets
- 費用: `team/cost_log.jsonl`（`python3 sc_cost.py summary YYYY-MM`）。画像の再生成が増えていないか
- 公開後の反応: `team/proxy_metrics.jsonl`（`sc_proxy_metrics.py`、公開後3日・7日）。14日窓が揃う前の暫定の確認用
