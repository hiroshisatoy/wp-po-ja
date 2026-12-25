# 多 pass 監査（「N 回チェック」）手順

仕上げ監査、またはユーザーから **「N 回チェック / 確認 / 繰り返して」**（例: 10回チェック）と指示された場合の手順。

## 原則
- **同じコマンドをシェルで N 回ループすることは禁止。**
- 各 pass で異なる観点スライス（`wpja review --aspect ...` / `wpja audit`）を確認し、**問題があれば `wpja apply --replace` で修正してから** 次の pass に進む。
- 応答では各 pass の番号・観点・修正有無を簡潔に報告する。

## 観点ローテーション

- **標準仕上げ（回数指定なし）**: Pass 1 → Pass 2 → Pass 3 の 3 pass を実施。
- **N 回指定時**: Pass 1〜10 を順番に N 回実施（10回超は2周目で修正箇所の周辺整合を重点確認）。

| Pass | 観点 | 実行コマンド・確認内容 |
|---|---|---|
| 1 | 構造・機械監査 | `python3 -m wpja audit --slug {slug} --severity warning`（未翻訳・タグ・プレースホルダー・記号・スペース違反をゼロにする） |
| 2 | ドメイン用語の一貫性 | `python3 -m wpja review --slug {slug} --aspect terms`（プラグイン固有の英単語に対する訳語ぶれを統一） |
| 3 | 長文の自然さ・直訳崩れ | `python3 -m wpja review --slug {slug} --aspect long` + `wpja audit --rule R04`（主語述語のねじれ、受動態、「あなた」、冗長語を修正） |
| 4 | UI ラベル・メニュー統一 | `python3 -m wpja review --slug {slug} --aspect ui`（ボタンの体言止め、メニュー「」囲み、`View`→表示） |
| 5 | 変更履歴・FAQ の文体 | `python3 -m wpja review --slug {slug} --aspect changelog` / `--aspect faq`（体言止め、疑問符 ` ?`、「はい。」） |
| 6 | カタカナ語・複合語表記 | `python3 -m wpja audit --slug {slug} --rule R01,W01`（カタカナ語間スペース・長音・Glossary 準拠） |
| 7 | 本体 PO と README PO の整合 | `stable` の機能名・設定画面名が `readme` の説明文中でも同じ呼称になっているか横断確認 |
| 8 | HTML・リンク・コード境界 | リンクテキストと前後助詞のつながり、`<code>` 前後の英日スペースを確認 |
| 9 | 差分集中レビュー | `python3 -m wpja audit --slug {slug} --changed-only` で今回変更した全エントリを再点検 |
| 10 | 最終総合検証 | `python3 -m wpja finish --slug {slug}` でエラー・警告・原文非破壊を最終確認 |
