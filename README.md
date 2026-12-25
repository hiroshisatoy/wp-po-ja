# wp-po-ja (`wpja`)

WordPress.org のプラグイン・テーマ・readme 向け日本語 (`.po`) 翻訳・監査を、**外部 Python 依存ゼロ・ロスレス構文木 (CST)・最小トークン消費**で行う統合 CLI & AI エージェントスキルです。

## 特徴

- **単一 CLI (`wpja`) に完全統合**: スラッグ解決、WordPress.org 翻訳統計取得、PO ダウンロード、ワークパケット抽出、一括反映、3階層監査、観点別レビュー、最終検証・コミットまで1つのツールで完結します。
- **外部 Python パッケージ依存ゼロ**: Python 3.10 以上の標準ライブラリのみで動作します（`polib` 不要）。
- **構造上の原文・ヘッダー完全保護 (Lossless CST)**: PO ファイルのコメント・折り返し・`msgid`・ヘッダーを一切再フォーマットせず、`msgstr` の文字範囲のみを差し替えます。
- **短縮 ID & ファイル横断デデュプリケーション**: `stable` と `stable-readme` に共通する原文を8文字の短縮 ID (`a3f9c12b` 等) で1件に束ね、`{id: "訳文"}` だけで全対象 PO に同時反映します。AI が長大な英語 `msgid` を JSON に書き写す必要がなく、ファイル間の訳語ぶれも原理的に発生しません。
- **動的 Glossary & 翻訳メモリ (TM) 注入**: 各 `msgid` に出現する英単語だけを判定し、その文に関係する WordPress 日本語用語ルールと既存訳・類似訳をエントリ単位で自動添付します。
- **書き込み時リアルタイム監査ゲート (Write-time Lint Gate)**: 反映時点でプレースホルダー・HTML タグ・全角英数記号・`msgfmt -c` を検証し、破損した翻訳の書き込みを未然にブロックします。

## 必要なもの

- Python 3.10 以降（追加パッケージ不要）
- GNU gettext の `msgfmt`（構文チェック用、推奨）
- Git

## クイックスタート

インストール不要でリポジトリルートから `python3 -m wpja`（または `./scripts/wpja`）として実行できます。`pip install -e .` で `wpja` コマンドとして導入することも可能です。

### 1. スラッグ解決と最新翻訳統計の確認 (`inspect`)

```bash
python3 -m wpja inspect two-factor
python3 -m wpja inspect 'https://wordpress.org/plugins/two-factor/'
```

### 2. PO ファイルの取得とベースコミット (`sync`)

```bash
python3 -m wpja sync two-factor -p stable,stable-readme
```

`--status all|current|untranslated|waiting|changesrequested|fuzzy|warnings` で GlotPress のフィルター別エクスポートにも対応しています。取得・更新された PO のみが自動コミットされます。

### 3. 翻訳・修正ワークパケットの抽出 (`batch`)

```bash
python3 -m wpja batch --slug two-factor -p stable,stable-readme -o /tmp/two-factor-batch.json
```

外部ディレクトリの既存 PO 群を翻訳メモリとして参照したい場合は、`--tm-dir /path/to/po` または環境変数 `WPJA_TM_DIR=/path/to/po` を指定できます。

### 4. 短縮 ID での一括反映 (`apply`)

```json
{
  "a3f9c12b": "変更を保存",
  "d01e88aa": {"0": "%d件の項目"}
}
```

```bash
python3 -m wpja apply --slug two-factor -p stable,stable-readme /tmp/two-factor-ans.json --normalize
# 既存訳を修正する場合は --replace を追加
```

### 5. 3階層監査 (`audit`) と観点別レビュー (`review`)

```bash
# error / warning / review の3階層監査（--changed-only で Git 差分のみ監査も可）
python3 -m wpja audit --slug two-factor -p stable,stable-readme

# 多 pass 監査向けの観点別スライス出力 (ui / changelog / faq / long / terms)
python3 -m wpja review --slug two-factor --aspect terms
python3 -m wpja review --slug two-factor --aspect ui
```

### 6. 最終検証と PO 限定コミット (`finish`)

```bash
python3 -m wpja finish --slug two-factor -p stable,stable-readme --commit
```

`msgfmt -c`、`HEAD` とのヘッダー・`msgid` 完全一致、未翻訳ゼロ、重大エラーなしを一括確認し、変更した PO のみをコミットして成果物リンクを出力します。

## ディレクトリ構成

- `wpja/`: コアパッケージ
  - `cst.py`: ロスレス PO 具象構文木パーサ & アトミックライター
  - `glossary.py`: WordPress 日本語用語ルール & エントリ別動的マッチャ
  - `tm.py`: ローカル翻訳メモリ（完全一致・トークン類似度検索）
  - `linter.py`: 3階層監査エンジン & 安全な記号/空白正規化
  - `review.py`: 多 pass 監査用の観点別スライサー (`ui`, `changelog`, `faq`, `long`, `terms`)
  - `glotpress.py`: スラッグ解決・翻訳統計取得・PO ダウンローダ・Git 連携
  - `cli.py`: `wpja` サブコマンド実装
- `scripts/wpja`: ゼロインストール実行ラッパー
- `skills/wp-po-ja/`: AI エージェント用統合スキルとリファレンス
- `tests/`: ユニットテスト一式
- `AGENTS.md`: エージェント向け自動認識ルール

## ライセンス

[GPL-2.0-or-later](LICENSE)
