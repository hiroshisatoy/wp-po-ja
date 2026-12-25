# WP PO JA

エージェント向けの翻訳・監査スキルは [`skills/wp-po-ja/SKILL.md`](skills/wp-po-ja/SKILL.md) に集約されている。**作業開始前に必ず読むこと。**

## 翻訳リクエストの自動認識

ユーザーメッセージに **「翻訳」** と **プラグイン名・スラッグ・URL** が含まれるときは、PO を取得して日本語へ翻訳・検証する依頼として扱い、統合 CLI `python3 -m wpja` で次の順に進める:

1. [`skills/wp-po-ja/SKILL.md`](skills/wp-po-ja/SKILL.md) を読む
2. `python3 -m wpja inspect "<入力>"` でスラッグ解決と WordPress.org 最新翻訳統計を取得・提示し、翻訳対象プロジェクト (`stable`, `stable-readme`, `dev`, `dev-readme`) をユーザーに確認する（既に対象が明示されていれば統計を提示して指定対象へ進む）
3. `python3 -m wpja sync {slug} -p <確定プロジェクト>` で PO を取得し、変更 PO のみを即時コミットする
4. `python3 -m wpja batch --slug {slug} -p <対象>` で重複統合・用語集/翻訳メモリ注入済みのワークパケットを取得し、`python3 -m wpja apply --slug {slug} -p <対象> <ans.json> --normalize` で短縮 ID により一括反映する
5. `python3 -m wpja review --aspect ...` と `python3 -m wpja audit` で多 pass 監査を行う（「N 回チェック」指定時はシェルループではなく N 回観点を変えて監査・修正する）
6. `python3 -m wpja finish --slug {slug} -p <対象> --commit` で構文・原文非破壊・未翻訳ゼロを検証して変更 PO のみをコミットし、翻訳済み PO へのクリック可能な絶対パスリンクを含めて報告する

作業用の一時 JSON は `/tmp/` に置き、リポジトリに残さない。コミットメッセージは日本語で書く。
