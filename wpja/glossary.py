"""Official WordPress Japanese Glossary rules and per-entry dynamic term injector.

Serves as the single source of truth for:
1. Dynamic per-entry glossary hints injected into `wpja batch` work packets so the
   AI agent receives ONLY the glossary terms relevant to each English string.
2. Banned/discouraged Japanese surface forms checked by `wpja.linter`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TAG_AND_CODE_STRIP_RE = re.compile(
    r"<code\b[^>]*>.*?</code>|<pre\b[^>]*>.*?</pre>|`[^`]*`|<[^>]+>|https?://\S+",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class GlossaryTerm:
    """English term pattern and its canonical WordPress Japanese translation."""

    en: str
    ja: str
    pattern: re.Pattern[str]
    note: str = ""


def _term(en: str, ja: str, regex: str | None = None, note: str = "") -> GlossaryTerm:
    pat_str = regex if regex is not None else rf"\b{re.escape(en)}(?:s|es)?\b"
    return GlossaryTerm(
        en=en,
        ja=ja,
        pattern=re.compile(pat_str, re.IGNORECASE),
        note=note,
    )


# Ordered longest/most-specific phrases first so per-entry hints are clean and precise.
EN_TO_JA_GLOSSARY: tuple[GlossaryTerm, ...] = (
    _term("is not allowed to", "〜する権限がありません", r"\b(?:is|are)\s+not\s+allowed\s+to\b", "3-3"),
    _term("Sorry,", "(「すみません」は訳さず省略)", r"^\s*Sorry\s*,", "3-4"),
    _term("out of the box", "初期状態で / 標準で", r"\bout[- ]of[- ]the[- ]box\b"),
    _term("It is important that", "〜することが重要です", r"\bIt\s+is\s+important\s+that\b"),
    _term("Abilities API", "Abilities API", r"\bAbilities\s+API\b", "翻訳しない"),
    _term("Google Tag Manager", "Google タグマネージャー", r"\bGoogle\s+Tag\s+Manager\b"),
    _term("Google Analytics", "Google アナリティクス", r"\bGoogle\s+Analytics\b"),
    _term("Google Consent Mode", "Google 同意モード", r"\bGoogle\s+Consent\s+Mode\b"),
    _term("Media Library", "メディアライブラリ", r"\bMedia\s+Library\b"),
    _term("Super Admin", "特権管理者", r"\bSuper\s+Admins?\b"),
    _term("Site Editor", "サイトエディター", r"\bSite\s+Editor\b"),
    _term("Block Editor", "ブロックエディター", r"\bBlock\s+Editor\b"),
    _term("Featured Image", "アイキャッチ画像", r"\bFeatured\s+Images?\b"),
    _term("template part", "テンプレートパーツ", r"\btemplate\s+parts?\b"),
    _term("block pattern", "ブロックパターン", r"\bblock\s+patterns?\b"),
    _term("synced pattern", "同期パターン", r"\bsynced\s+patterns?\b"),
    _term("alternative text", "代替テキスト", r"\b(?:alternative|alt)\s+text\b"),
    _term("meta description", "メタディスクリプション", r"\bmeta\s+descriptions?\b"),
    _term("AI connector", "AI コネクタ", r"\bAI\s+connectors?\b"),
    _term("eCommerce", "eコマース", r"\be-?commerce\b", "英日スペース例外"),
    _term("Gutenberg", "Gutenberg", r"\bGutenberg\b", "翻訳しない"),
    _term("WordPress", "WordPress", r"\bWordPress\b", "常に WordPress"),
    _term("role", "権限グループ", r"\b(?:user\s+)?roles?\b"),
    _term("capability", "権限", r"\bcapabilit(?:y|ies)\b"),
    _term("ability", "アビリティ", r"\babilit(?:y|ies)\b", "WP権限文脈なら「権限」"),
    _term("connector", "コネクタ", r"\bconnectors?\b"),
    _term("device", "端末"),
    _term("browser", "ブラウザー"),
    _term("provider", "プロバイダー"),
    _term("parameter", "パラメーター"),
    _term("library", "ライブラリ"),
    _term("security", "セキュリティ", r"\bsecurity\b"),
    _term("author", "作成者", note="プラグイン文脈"),
    _term("integration", "連携"),
    _term("tracking", "追跡", r"\btracking\b", "機能固有名はトラッキング可"),
    _term("placement", "配置"),
    _term("taxonomy", "タクソノミー", r"\btaxonom(?:y|ies)\b"),
    _term("term", "ターム", note="タクソノミー文脈"),
    _term("multisite", "マルチサイト", r"\bmultisite\b"),
    _term("administrator", "管理者"),
    _term("contributor", "寄稿者"),
    _term("subscriber", "購読者"),
    _term("editor", "エディター", note="権限グループ文脈では「編集者」"),
    _term("customizer", "カスタマイザー"),
    _term("dashboard", "ダッシュボード"),
    _term("toolbar", "ツールバー"),
    _term("sidebar", "サイドバー"),
    _term("widget", "ウィジェット"),
    _term("shortcode", "ショートコード"),
    _term("permalink", "パーマリンク"),
    _term("slug", "スラッグ"),
    _term("excerpt", "抜粋"),
    _term("revision", "リビジョン"),
    _term("attachment", "添付ファイル"),
    _term("trash", "ゴミ箱", r"\btrash\b"),
    _term("hook", "フック"),
    _term("filter", "フィルター"),
    _term("nonce", "nonce", r"\bnonces?\b"),
    _term("cookie", "Cookie"),
    _term("documentation", "ドキュメント", r"\bdocumentation\b"),
    _term("website", "サイト / Web サイト"),
    _term("sentiment", "感情", r"\bsentiment\b"),
    _term("toxicity", "有害性", r"\btoxicity\b"),
    _term("enabled", "有効化", r"\benabled\b"),
    _term("disabled", "無効化", r"\bdisabled\b"),
    _term("View", "表示", r"^View\b", "閲覧・見るは避ける (3-2)"),
)


# Banned or discouraged Japanese expressions -> (Rule pattern, preferred suggestion, severity)
# severity: "warning" (clear glossary/style violation) or "review" (context-dependent check)
JA_BANNED_TERMS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"デバイス"), "端末", "warning"),
    (re.compile(r"ユーザーロール"), "権限グループ", "warning"),
    (re.compile(r"[Ee][ \t]+コマース|Eコマース|e[ \t]+コマース"), "eコマース", "warning"),
    (re.compile(r"プロバイダ(?!ー)"), "プロバイダー", "warning"),
    (re.compile(r"パラメータ(?!ー)"), "パラメーター", "warning"),
    (re.compile(r"Alt[ \t]*テキスト"), "代替テキスト", "warning"),
    (re.compile(r"下さい"), "ください (3-6)", "warning"),
    (re.compile(r"全て"), "すべて (3-6)", "warning"),
    (re.compile(r"既に"), "すでに (3-6)", "warning"),
    (re.compile(r"グーテンベルク"), "Gutenberg", "warning"),
    (re.compile(r"すみません"), "省略する (3-4 Sorry,...)", "warning"),
    (re.compile(r"セキュリティー"), "セキュリティ", "warning"),
    (re.compile(r"ブラウザ(?!ー)"), "ブラウザー", "warning"),
    (re.compile(r"ライブラリー"), "ライブラリ", "warning"),
    (re.compile(r"ウェブサイト"), "サイト / Web サイト", "warning"),
    (re.compile(r"クッキー(?!名)"), "Cookie", "warning"),
    (re.compile(r"ドキュメンテーション"), "ドキュメント", "warning"),
    (re.compile(r"キャパビリティ"), "権限", "warning"),
    (re.compile(r"スーパー管理者"), "特権管理者", "warning"),
    (re.compile(r"メタ説明"), "メタディスクリプション", "warning"),
    (re.compile(r"あなたのワードプレス"), "お使いの WordPress / サイト (3-5)", "warning"),
    (re.compile(r"あなた"), "省略または「サイト」「お使いの」「独自の」を検討 (3-5)", "review"),
    (re.compile(r"排出"), "「削除」「片付け」等の自然な訳を検討 (drain 直訳注意)", "review"),
    (re.compile(r"箱から"), "「初期状態で」「標準で」を検討 (out of the box)", "review"),
)


def match_glossary_for_source(msgid: str, msgid_plural: str = "") -> dict[str, str]:
    """Return a compact `{en: ja}` dict of glossary rules matching words in `msgid`."""
    combined = f"{msgid}\n{msgid_plural}" if msgid_plural else msgid
    clean = TAG_AND_CODE_STRIP_RE.sub(" ", combined)
    hits: dict[str, str] = {}
    for term in EN_TO_JA_GLOSSARY:
        if term.pattern.search(clean):
            label = f"{term.ja} ({term.note})" if term.note else term.ja
            hits[term.en] = label
    return hits
