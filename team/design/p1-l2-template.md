# L2 基準の効き目点検（SC 月次評価テンプレート）

2026-11-30 制定（handoff 2026-11-30-015）。LW の p1-l2-template.md（正本は lamp-whisper）の考え方を、SC の月次評価に合う形にしたもの。
LW の原文を直接読めない環境で作ったため、LW 側の最新版と差が出たら編集長マーカスが突き合わせて直す。

## 目的

QA の基準・上限・チェック項目（画像QA の TEXT/STYLE など、`team/qa_limits.json`、`team/qa_format.md`）が
**実際に効いているか**を月に1回点検する。「基準を足しただけで、効いたかを見ていない」状態を防ぐ。

## いつ・誰が

`/sc-analytics` の月次評価（第2月曜、`sc-manager`）の STEP 4 の中で、「改善アクションの判定」の次に行う。
学習版は `/learn-analytics`（第4月曜）で同じ表を使う。

## 材料（SC で取れるもの）

| 材料 | 取り方 |
|---|---|
| 再生成・再試行の回数 | `team/work_log.jsonl` の retries・result（`python3 team_log.py summary --month YYYY-MM`） |
| 上限到達・エスカレーション | work_log の result=escalated、`team/qa_state.json` の editor_resets |
| 基準を通ったのに指摘された件数 | `team_log.py feedback` の source=user/viewer（severity 別） |
| 費用への影響 | `team/cost_log.jsonl`（`sc_cost.py summary YYYY-MM`）。画像の再生成が増えていないか |
| 公開後3日・7日の代替指標 | `team/proxy_metrics.jsonl`（`sc_proxy_metrics.py`）。14日窓が揃う前の暫定の確認用 |

## 月次評価に載せる表

```
## 基準の効き目点検
| 基準（出典） | 今月の発動回数 | すり抜け（基準を通ったが後で指摘） | 手戻り・費用 | 判定（効いた／効かない／空振り／判定不能） | 次の一手 |
```

判定の目安:
- **効いた**: 発動し、すり抜けが無い（または前月より減った）
- **効かない**: すり抜けが出ている → 基準の文言・検査方法を直す改善アクションを出す
- **空振り**: 3か月続けて発動0。外す・緩める候補（外すのはユーザー承認が要る提案に回す）
- **判定不能**: n<6 や記録不足。無理に決めず、記録の方法を直す

## 注意

- 少ない本数（n<6）の差で基準を変えない（sc-manager の「評価の注意」と同じ）
- 基準を増やすより、効かない基準を直す・外す提案を優先する
- 上限（qa_limits.json）を変える提案は、編集長の判断で出し、制作工程の挙動が変わるものは人の承認を得る
