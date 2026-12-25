---
name: wp-po-ja
description: >-
  WordPress.org のプラグイン・テーマ・readme の PO ファイルを統合 CLI (wpja) で日本語へ
  高速かつ安全に翻訳・監査する。スラッグ特定・翻訳統計確認・PO 取得・短縮 ID バッチ抽出・
  動的用語集/翻訳メモリ参照・即時監査ゲート付き反映・多 pass 観点別レビュー・最終検証に対応。
  ALWAYS use when the user asks to translate or audit a WordPress plugin/theme PO
  (e.g. "two-factor を翻訳して", "10回チェックして"). When N回チェック is requested, run N
  distinct review passes using `wpja review --aspect` and `wpja audit`, NOT a shell loop.
---

# WP PO JA (`wpja`)

WordPress.org のプラグイン・readme などの `.po` ファイルを、外部依存ゼロの統合 CLI `python3 -m wpja` で最小ターン・最小トークンかつ非破壊（ロスレス CST）に日本語 (`ja`) へ翻訳・監査する。

## 標準 5 ステップ (翻訳リクエスト時)

1. **調査と対象確認 (`inspect`)**
   ```bash
   python3 -m wpja inspect "<スラッグ / URL / プラグイン名>"
   ```
   - プラグイン名からの推測 (`inferred`) は実在を確認する。
   - 取得したプロジェクト別統計表と翻訳状況 URL をユーザーに提示し、**どのプロジェクト (`stable`, `stable-readme`, `dev`, `dev-readme`) を翻訳するか確認して回答を待つ**（ユーザーが既に対象を明示している場合は統計を提示してそのまま進む。推測値は出さない）。

2. **PO 取得とベースコミット (`sync`)**
   ```bash
   python3 -m wpja sync {slug} -p stable,stable-readme
   ```
   検証済み PO を `po/` に保存し、変更された PO のみを直ちに自動コミットする。

3. **重複統合ワークパケット抽出 (`batch`)**
   ```bash
   python3 -m wpja batch --slug {slug} -p stable,stable-readme -o /tmp/{slug}-batch.json
   ```
   - `stable` と `readme` の同一原文は **8文字の短縮 `id` で1件に自動統合**される。
   - 各エントリには該当英単語だけの動的 `glossary` ヒントと、既存訳 `tm_exact` / 類似訳 `tm_similar` が自動注入されている。細かなスタイル規則で迷ったときだけ [`references/style-guide.md`](references/style-guide.md) を参照する。

4. **短縮 ID による一括反映 & 即時ゲート (`apply`)**
   `msgid` 全文を書き写さず、`{id: "訳文"}`（複数形は `{id: {"0": "訳文"}}`）のコンパクト JSON を作成して反映する:
   ```bash
   python3 -m wpja apply --slug {slug} -p stable,stable-readme /tmp/{slug}-ans.json --normalize
   # 既存訳の上書き修正を含む場合は --replace を追加
   ```
   - 本体と README の該当エントリへ同時に書き込まれ、ファイル間の訳語ぶれが発生しない。
   - 書き込み時点でプレースホルダー・HTML タグ・全角英数記号・`msgfmt` が自動検証される。出力された `[監査メモ]` の警告があれば続けて修正する。

5. **多 pass 監査 (`review` / `audit`) → 最終検証・コミット (`finish`)**
   - 仕上げ監査（標準 2〜3 pass、またはユーザー指定「N 回チェック」）は [`references/multipass-review.md`](references/multipass-review.md) に従い、`wpja review --aspect ui|changelog|faq|long|terms` と `wpja audit --changed-only` で観点を変えて実施する（**シェルループ禁止**）。
   - 完了時は 1 コマンドで構文・原文保護 (`HEAD` 比較)・未翻訳ゼロを検証して PO のみをコミットする:
     ```bash
     python3 -m wpja finish --slug {slug} -p stable,stable-readme --commit
     ```
   - 出力された**翻訳済み PO へのクリック可能な絶対パス Markdown リンク**を完了報告に必ず含める。

## 絶対ルール

- **ヘッダー・`msgid` 不変**: 直接テキスト編集でヘッダーや `msgid` / コメントを触らない（`wpja apply` はロスレス CST により `msgstr` 以外の変更が構造上不可能）。
- **日本語複数形 (`nplurals=1`)**: `msgstr[0]` のみ使用（`msgstr[1]` 追加禁止）。
- **非翻訳対象**: プラグイン名、ブランド名 (`WordPress`, `Gutenberg` 等)、`<code>` 内コード、関数/変数名、URL は翻訳しない。
- **リポジトリ衛生**: 作業用 JSON は `/tmp/` に置き、リポジトリに残さない。コミットメッセージは日本語にする。
