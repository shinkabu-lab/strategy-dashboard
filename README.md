# 戦略リターン・ダッシュボード

Notion「株」DB の戦略を、設定日から毎日フォワードテストした結果（%のみ）を GitHub Pages に表示します。

- 実行: 平日 18:30 JST（`.github/workflows/dashboard.yml`）
- 本体: `build_dashboard.py` → `docs/index.html`, `docs/data.json`
- キオクシアブレイク: `kioxia_eval.py` が J-Quants の1分足から毎回計算し直す。設定日より前の検証結果は `history/kioxia.csv`（日ごとの損益%）
- 戦略一覧: `strategies.json`（Notion の「ダッシュボードID」「日付」があればそちらを優先）

## Secrets
| 名前 | 内容 |
|---|---|
| `GH_READ_TOKEN` | 戦略リポジトリを読むだけの Fine-grained トークン（Contents: Read-only） |
| `JQUANTS_API_KEY` | TOPIX 取得用 |
| `NOTION_TOKEN` | Notion インテグレーションのトークン（「株」DBだけに接続） |
| `ELITE_REPO` | 5エンジンの戦略リポジトリ（owner/name）。ログで伏せ字にするため Secret |
| `STORM_REPO` | 嵐待ち3段ロケットの戦略リポジトリ（owner/name） |
| `THEMEB_CSV_URL` | 株探テーマ新案Bの判定CSV（daily_leverage_history.csv）のGoogle Drive共有リンク |
