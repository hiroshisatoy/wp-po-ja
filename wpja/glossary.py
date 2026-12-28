"""Official WordPress Japanese Glossary rules, CSV loader, and EN->JA compliance checker.

Serves as the single source of truth for:
1. Loading the bundled WordPress.org Japanese official glossary CSV
   (`wpja/data/wporg-ja-glossary.csv`, refreshable via `wpja glossary --sync`)
   and merging it with curated WordPress Japanese style-guide rules.
2. Dynamic per-entry glossary hints injected into `wpja batch` work packets so the
   AI agent receives ONLY the glossary terms relevant to each English string.
3. Banned/discouraged Japanese surface forms (`JA_BANNED_TERMS`) AND source-to-target
   (`msgid` x `msgstr`) glossary compliance checks (`check_glossary_compliance`)
   used by `wpja.linter`.
"""

from __future__ import annotations

import csv
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.request import Request, urlopen

OFFICIAL_GLOSSARY_CSV_URL = (
    "https://translate.wordpress.org/locale/ja/default/glossary/-export/"
)
BUNDLED_GLOSSARY_CSV = Path(__file__).resolve().parent / "data" / "wporg-ja-glossary.csv"
USER_AGENT = "wpja/2.0 (+https://translate.wordpress.org/)"

TAG_AND_CODE_STRIP_RE = re.compile(
    r"<code\b[^>]*>.*?</code>|<pre\b[^>]*>.*?</pre>|`[^`]*`|<[^>]+>|https?://[^\s<>\"']+",
    re.IGNORECASE | re.DOTALL,
)
CODE_BLOCK_ONLY_RE = re.compile(
    r"<code\b[^>]*>.*?</code>|<pre\b[^>]*>.*?</pre>|`[^`]*`|https?://[^\s<>\"']+",
    re.IGNORECASE | re.DOTALL,
)
PH_STRIP_RE = re.compile(r"%(?:\d+\$)?[sdifuxX]|%hash%|\{\{[^}]+\}\}")


@dataclass(frozen=True)
class GlossaryTerm:
    """English term pattern and its canonical WordPress Japanese translation(s)."""

    en: str
    ja: str
    pattern: re.Pattern[str]
    note: str = ""
    accepted_ja: tuple[str, ...] = ()
    check_severity: str | None = None  # "warning" | "review" | None (hint-only)
    show_in_batch: bool = True

    @property
    def expected_variants(self) -> tuple[str, ...]:
        if self.accepted_ja:
            return self.accepted_ja
        parts = [p.strip() for p in self.ja.split("/") if p.strip()]
        return tuple(parts) if parts else ((self.ja,) if self.ja else ())


def _build_english_pattern(en: str, regex: str | None = None) -> re.Pattern[str]:
    if regex is not None:
        return re.compile(regex, re.IGNORECASE)
    escaped = re.escape(en)
    # Allow simple plural suffix on alphabetic single/compound nouns ending in a letter
    if re.search(r"[A-Za-z]$", en) and not en.endswith(("s", "S")):
        pat_str = rf"\b{escaped}(?:s|es)?\b"
    else:
        pat_str = rf"\b{escaped}\b"
    return re.compile(pat_str, re.IGNORECASE)


def _term(
    en: str,
    ja: str,
    regex: str | None = None,
    note: str = "",
    *,
    accepted_ja: tuple[str, ...] = (),
    check_severity: str | None = None,
    show_in_batch: bool = True,
) -> GlossaryTerm:
    return GlossaryTerm(
        en=en,
        ja=ja,
        pattern=_build_english_pattern(en, regex),
        note=note,
        accepted_ja=accepted_ja,
        check_severity=check_severity,
        show_in_batch=show_in_batch,
    )


# High-confidence unambiguous WordPress terms checked as Tier 2 (`warning`) when missing
# from `msgstr` despite appearing in `msgid`.
STRICT_WARNING_TERMS: frozenset[str] = frozenset(
    {
        "featured image",
        "media library",
        "permalink",
        "multisite",
        "super admin",
        "screen options",
        "bulk actions",
        "custom post type",
        "full site editing",
        "site editor",
        "block editor",
        "synced pattern",
        "block pattern",
        "template part",
        "shortcode",
        "widget",
        "dashboard",
        "customizer",
        "taxonomy",
        "pingback",
        "trackback",
        "bookmarklet",
        "distraction free writing",
        "spotlight mode",
        "drop cap",
        "admin bar",
        "action hook",
        "filter hook",
        "media uploader",
        "meta description",
        "google tag manager",
        "google analytics",
        "google consent mode",
        "ecommerce",
        "gutenberg",
        "wordpress",
        "abilities api",
        "buddypress",
        "wordcamp",
        "xml-rpc",
        "browser",
        "device",
        "provider",
        "placeholder",
        "tagline",
        "strikethrough",
        "troubleshooting",
        "data erasure request",
        "wordpress dashboard",
        "two-factor authentication",
        "two factor authentication",
    }
)

# Context-dependent official WordPress terms checked as Tier 3 (`review`) when missing
# from `msgstr`. Excludes ultra-generic English words that legitimately translate freely.
REVIEW_CHECK_TERMS: frozenset[str] = frozenset(
    {
        "pagination",
        "role",
        "capability",
        "excerpt",
        "revision",
        "attachment",
        "slug",
        "trash",
        "contributor",
        "subscriber",
        "administrator",
        "classic editor",
        "code editor",
        "color scheme",
        "conditional tag",
        "contact form",
        "default theme",
        "featured post",
        "hosting provider",
        "name server",
        "nameserver",
        "post format",
        "post status",
        "post thumbnail",
        "post type",
        "template hierarchy",
        "unified toolbar",
        "sticky",
        "deprecated",
        "referrer",
        "repository",
        "responsive",
        "return value",
        "toolbar",
        "sidebar",
        "category",
        "query",
        "navigation",
        "profile",
        "draft",
        "plugin",
        "theme",
        "gallery",
        "feed",
        "spam",
        "directory",
        "folder",
        "server",
        "domain mapping",
        "domain registrar",
        "embed block",
        "numbered list",
        "bullet list",
        "preformatted",
        "self-hosted",
        "ai connector",
        "alternative text",
        "text editor",
        "text block",
        "reusable block",
        "reusable template",
        "poster image",
        "character set",
        "character code",
        "character entity reference",
        "content delivery network",
        "inserter tool",
        "inserter",
        "quick post",
        "admin panel",
        "advanced settings",
    }
)

# Ultra-generic English words present in the official CSV that are noisy in `wpja batch`
# hints because they appear in almost every sentence and rarely need reminder hints.
BATCH_HINT_STOPWORDS: frozenset[str] = frozenset(
    {
        "all",
        "already",
        "area",
        "content",
        "drop",
        "error",
        "hide",
        "invalid",
        "is required",
        "item",
        "match",
        "object",
        "page",
        "post",
        "required",
        "screen",
        "single",
        "site",
        "status",
        "string",
        "thought",
        "update",
        "user",
        "valid",
        "view",
    }
)

# Extra accepted Japanese surface forms for specific terms so valid natural inflections
# or established WordPress.org variants do not trigger false positives.
EXTRA_ACCEPTED_JA: dict[str, tuple[str, ...]] = {
    "two-factor authentication": ("2要素認証", "二要素認証"),
    "two factor authentication": ("2要素認証", "二要素認証"),
    "sticky": ("先頭固定表示", "先頭に固定"),
    "self-hosted": ("インストール型",),
    "e-mail": ("メール",),
    "email": ("メール",),
    "permalink": ("パーマリンク",),
    "parameter": ("パラメーター",),
    "provider": ("プロバイダー",),
    "browser": ("ブラウザー",),
    "device": ("端末",),
    "wordpress": ("WordPress",),
    "gutenberg": ("Gutenberg",),
    "ecommerce": ("eコマース",),
    "super admin": ("特権管理者",),
    "admin bar": ("管理バー", "ツールバー"),
    "query": ("クエリー",),
    "category": ("カテゴリー",),
    "folder": ("フォルダー",),
    "directory": ("ディレクトリ",),
    "server": ("サーバー",),
    "classic editor": ("Classic Editor", "旧エディター", "クラシックエディター"),
    "alternative text": ("代替テキスト", "代替 (alt) テキスト"),
}

# Curated WordPress Japanese style-guide & domain rules (takes priority over CSV for
# matching keys when merging). Ordered longest/most-specific phrases first.
EN_TO_JA_GLOSSARY: tuple[GlossaryTerm, ...] = (
    _term("is not allowed to", "〜する権限がありません", r"\b(?:is|are)\s+not\s+allowed\s+to\b", "3-3"),
    _term("Sorry,", "(「すみません」は訳さず省略)", r"^\s*Sorry\s*,", "3-4"),
    _term("out of the box", "初期状態で / 標準で", r"\bout[- ]of[- ]the[- ]box\b"),
    _term("It is important that", "〜することが重要です", r"\bIt\s+is\s+important\s+that\b"),
    _term("Abilities API", "Abilities API", r"\bAbilities\s+API\b", "翻訳しない", check_severity="warning"),
    _term("Google Tag Manager", "Google タグマネージャー", r"\bGoogle\s+Tag\s+Manager\b", check_severity="warning"),
    _term("Google Analytics", "Google アナリティクス", r"\bGoogle\s+Analytics\b", check_severity="warning"),
    _term("Google Consent Mode", "Google 同意モード", r"\bGoogle\s+Consent\s+Mode\b", check_severity="warning"),
    _term("Media Library", "メディアライブラリ", r"\bMedia\s+Library\b", check_severity="warning"),
    _term("Super Admin", "特権管理者", r"\bSuper\s+Admins?\b", check_severity="warning"),
    _term("Site Editor", "サイトエディター", r"\bSite\s+Editor\b", check_severity="warning"),
    _term("Block Editor", "ブロックエディター", r"\bBlock\s+Editor\b", check_severity="warning"),
    _term("Featured Image", "アイキャッチ画像", r"\bFeatured\s+Images?\b", check_severity="warning"),
    _term("template part", "テンプレートパーツ", r"\btemplate\s+parts?\b", check_severity="warning"),
    _term("block pattern", "ブロックパターン", r"\bblock\s+patterns?\b", check_severity="warning"),
    _term("synced pattern", "同期パターン", r"\bsynced\s+patterns?\b", check_severity="warning"),
    _term(
        "alternative text",
        "代替テキスト",
        r"\b(?:alternative|alt)\s+text\b",
        accepted_ja=("代替テキスト", "代替 (alt) テキスト"),
        check_severity="review",
    ),
    _term("meta description", "メタディスクリプション", r"\bmeta\s+descriptions?\b", check_severity="warning"),
    _term("AI connector", "AI コネクタ", r"\bAI\s+connectors?\b", check_severity="review"),
    _term("eCommerce", "eコマース", r"\be-?commerce\b", "英日スペース例外", check_severity="warning"),
    _term("Gutenberg", "Gutenberg", r"\bGutenberg\b", "翻訳しない", check_severity="warning"),
    _term("WordPress", "WordPress", r"\bWordPress\b", "常に WordPress", check_severity="warning"),
    _term("role", "権限グループ", r"\b(?:user\s+)?roles?\b", check_severity="review"),
    _term("capability", "権限", r"\bcapabilit(?:y|ies)\b", check_severity="review"),
    _term("ability", "アビリティ", r"\babilit(?:y|ies)\b", "WP権限文脈なら「権限」"),
    _term("connector", "コネクタ", r"\bconnectors?\b"),
    _term("device", "端末", check_severity="warning"),
    _term("browser", "ブラウザー", check_severity="warning"),
    _term("provider", "プロバイダー", check_severity="warning"),
    _term("parameter", "パラメーター"),
    _term("library", "ライブラリ"),
    _term("security", "セキュリティ", r"\bsecurity\b"),
    _term("author", "作成者", note="プラグイン文脈"),
    _term("integration", "連携"),
    _term("tracking", "追跡", r"\btracking\b", "機能固有名はトラッキング可"),
    _term("placement", "配置"),
    _term("taxonomy", "タクソノミー", r"\btaxonom(?:y|ies)\b", check_severity="warning"),
    _term("term", "ターム", note="タクソノミー文脈"),
    _term("multisite", "マルチサイト", r"\bmultisite\b", check_severity="warning"),
    _term("administrator", "管理者", check_severity="review"),
    _term("contributor", "寄稿者", accepted_ja=("寄稿者", "コントリビューター", "貢献者"), check_severity="review"),
    _term("subscriber", "購読者", check_severity="review"),
    _term("editor", "エディター", note="権限グループ文脈では「編集者」"),
    _term("customizer", "カスタマイザー", check_severity="warning"),
    _term("dashboard", "ダッシュボード", check_severity="warning"),
    _term("toolbar", "ツールバー", check_severity="review"),
    _term("sidebar", "サイドバー", check_severity="review"),
    _term("widget", "ウィジェット", check_severity="warning"),
    _term("shortcode", "ショートコード", check_severity="warning"),
    _term("permalink", "パーマリンク", check_severity="warning"),
    _term("slug", "スラッグ", check_severity="review"),
    _term("excerpt", "抜粋", check_severity="review"),
    _term("revision", "リビジョン", check_severity="review"),
    _term("attachment", "添付ファイル", check_severity="review"),
    _term("trash", "ゴミ箱", r"\btrash\b", check_severity="review"),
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


def clear_glossary_caches() -> None:
    """Clear all in-process LRU caches after SQLite glossary updates."""
    _load_sqlite_scope_terms.cache_clear()
    get_merged_glossary.cache_clear()
    _get_checkable_glossary_and_prefilter.cache_clear()


def _rows_to_glossary_terms(
    rows: list[dict[str, str]],
    *,
    scope: str,
    slug: str = "",
) -> tuple[GlossaryTerm, ...]:
    """Convert raw SQLite rows into deduplicated GlossaryTerm tuples."""
    grouped: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        en = row["en"].strip()
        if not en:
            continue
        grouped.setdefault(en.lower(), []).append(row)

    terms: list[GlossaryTerm] = []
    for key, items in grouped.items():
        en_display = items[-1]["en"]
        ja_unique = list(dict.fromkeys(r["ja"].strip() for r in items if r["ja"].strip()))
        if not ja_unique:
            continue
        pos_set = {r.get("pos", "").strip().lower() for r in items if r.get("pos")}
        notes = [r["description"].strip() for r in items if r.get("description", "").strip()]
        raw_note = notes[-1][:60] if notes else ""
        if scope == "project":
            tag = f"project:{slug}"
            note = f"{tag}; {raw_note}" if raw_note else tag
            # Project glossary entries are plugin-authoritative: check nouns/phrases as review
            # (or warning if already a strict term), skip single-word generic verbs that inflect.
            is_single_verb = ("verb" in pos_set and "noun" not in pos_set and " " not in key)
            if key in STRICT_WARNING_TERMS:
                sev: str | None = "warning"
            elif is_single_verb or key in BATCH_HINT_STOPWORDS:
                sev = None
            else:
                sev = "review"
            accepted = tuple(ja_unique)
            show_batch = True
        else:
            note = raw_note
            accepted = EXTRA_ACCEPTED_JA.get(key, tuple(ja_unique))
            if key in STRICT_WARNING_TERMS:
                sev = "warning"
            elif key in REVIEW_CHECK_TERMS:
                sev = "review"
            else:
                sev = None
            show_batch = key not in BATCH_HINT_STOPWORDS

        terms.append(
            GlossaryTerm(
                en=en_display,
                ja=" / ".join(ja_unique),
                pattern=_build_english_pattern(en_display),
                note=note,
                accepted_ja=accepted,
                check_severity=sev,
                show_in_batch=show_batch,
            )
        )
    return tuple(terms)


@lru_cache(maxsize=32)
def _load_sqlite_scope_terms(
    db_path_str: str,
    scope: str,
    slug: str = "",
    locale: str = "ja",
    translation_set: str = "default",
) -> tuple[GlossaryTerm, ...]:
    from wpja.glossary_db import load_entries_from_db

    db_path = Path(db_path_str) if db_path_str else None
    rows = load_entries_from_db(
        db_path,
        scope=scope,
        slug=slug,
        locale=locale,
        translation_set=translation_set,
    )
    return _rows_to_glossary_terms(rows, scope=scope, slug=slug)


def resolve_glossary_csv_path(csv_path: Path | None = None) -> Path:
    """Resolve the active bundled/custom official glossary CSV path."""
    if csv_path is not None:
        return csv_path
    env_path = os.environ.get("WPJA_GLOSSARY_CSV", "").strip()
    if env_path:
        return Path(env_path)
    return BUNDLED_GLOSSARY_CSV


def sync_official_glossary(
    dest: Path | None = None,
    *,
    db_path: Path | None = None,
    locale: str = "ja",
    translation_set: str = "default",
) -> dict:
    """Sync the WordPress.org official locale glossary into SQLite (and optional CSV)."""
    from wpja.glossary_db import sync_locale_glossary_db

    result = sync_locale_glossary_db(
        db_path,
        locale=locale,
        translation_set=translation_set,
        also_write_csv=dest,
    )
    clear_glossary_caches()
    return result


def sync_project_glossary(
    slug: str,
    *,
    db_path: Path | None = None,
    locale: str = "ja",
    translation_set: str = "default",
    subprojects: tuple[str, ...] | None = None,
) -> dict:
    """Sync a WordPress.org project glossary (e.g. 'ai', 'woocommerce', 'meta/playground') into SQLite."""
    from wpja.glossary_db import sync_project_glossary_db

    result = sync_project_glossary_db(
        slug,
        db_path,
        locale=locale,
        translation_set=translation_set,
        subprojects=subprojects,
    )
    clear_glossary_caches()
    return result


@lru_cache(maxsize=32)
def get_merged_glossary(
    slug: str = "",
    db_path_str: str = "",
    locale: str = "ja",
    translation_set: str = "default",
) -> tuple[GlossaryTerm, ...]:
    """Return merged glossary terms ordered longest-first.

    Resolution priority (highest wins):
    1. Project glossary in SQLite for `slug` (plugin/project-specific rules)
    2. Curated style-guide rules (`EN_TO_JA_GLOSSARY`)
    3. Official Locale glossary in SQLite (seeded from bundled CSV)
    """
    from wpja.glossary_db import resolve_glossary_db_path

    resolved_db = str(resolve_glossary_db_path(Path(db_path_str) if db_path_str else None))
    by_key: dict[str, GlossaryTerm] = {}

    # Layer 1: Official Locale glossary from SQLite
    for t in _load_sqlite_scope_terms(resolved_db, "locale", "", locale, translation_set):
        by_key[t.en.lower()] = t

    # Layer 2: Curated style-guide rules (preserve rich notes and canonical JA variants)
    for t in EN_TO_JA_GLOSSARY:
        key = t.en.lower()
        if key in by_key:
            loc_term = by_key[key]
            merged_accepted = EXTRA_ACCEPTED_JA.get(
                key,
                tuple(dict.fromkeys((*t.expected_variants, *loc_term.expected_variants)))
                if t.check_severity == "review"
                else t.expected_variants,
            )
            by_key[key] = GlossaryTerm(
                en=t.en,
                ja=t.ja,
                pattern=t.pattern,
                note=t.note,
                accepted_ja=merged_accepted,
                check_severity=t.check_severity or loc_term.check_severity,
                show_in_batch=t.show_in_batch,
            )
        else:
            by_key[key] = t

    # Layer 3: Project glossary from SQLite (highest priority for this plugin/project)
    if slug:
        for t in _load_sqlite_scope_terms(resolved_db, "project", slug, locale, translation_set):
            key = t.en.lower()
            by_key[key] = t

    ordered = sorted(by_key.values(), key=lambda t: (-len(t.en), t.en.lower()))
    return tuple(ordered)


def _match_terms_with_span_masking(
    text: str,
    terms: tuple[GlossaryTerm, ...],
) -> list[GlossaryTerm]:
    """Match glossary terms longest-first, masking matched spans to prevent sub-word overlap."""
    clean = TAG_AND_CODE_STRIP_RE.sub(" ", text)
    clean = PH_STRIP_RE.sub(" ", clean)
    occupied = [False] * len(clean)
    matched: list[GlossaryTerm] = []

    for term in terms:
        found_unoccupied = False
        for m in term.pattern.finditer(clean):
            s, e = m.span()
            if s < e and not any(occupied[s:e]):
                found_unoccupied = True
                for i in range(s, e):
                    occupied[i] = True
        if found_unoccupied:
            matched.append(term)
    return matched


def match_glossary_for_source(
    msgid: str,
    msgid_plural: str = "",
    *,
    slug: str = "",
    db_path: Path | None = None,
) -> dict[str, str]:
    """Return a compact `{en: ja}` dict of glossary rules matching words in `msgid`."""
    combined = f"{msgid}\n{msgid_plural}" if msgid_plural else msgid
    db_str = str(db_path) if db_path else ""
    terms = get_merged_glossary(slug, db_str)
    matched = _match_terms_with_span_masking(combined, terms)
    hits: dict[str, str] = {}
    for term in matched:
        if not term.show_in_batch:
            continue
        label = f"{term.ja} ({term.note})" if term.note else term.ja
        hits[term.en] = label
    return hits


@dataclass(frozen=True)
class GlossaryMismatch:
    """A source-to-target (`msgid` x `msgstr`) official glossary compliance finding."""

    severity: str  # "warning" | "review"
    rule: str  # "W01_GLOSSARY_MISSING" | "R05_GLOSSARY_CHECK"
    en: str
    expected: tuple[str, ...]
    note: str = ""


@lru_cache(maxsize=32)
def _get_checkable_glossary_and_prefilter(
    slug: str = "",
    db_path_str: str = "",
) -> tuple[tuple[GlossaryTerm, ...], re.Pattern[str] | None]:
    """Return only checkable terms plus a single combined pre-filter regex."""
    terms = tuple(t for t in get_merged_glossary(slug, db_path_str) if t.check_severity)
    if not terms:
        return (), None
    combined = "|".join(f"(?:{t.pattern.pattern})" for t in terms)
    return terms, re.compile(combined, re.IGNORECASE)


def check_glossary_compliance(
    msgid: str,
    msgstr: str,
    msgid_plural: str = "",
    *,
    slug: str = "",
    db_path: Path | None = None,
) -> list[GlossaryMismatch]:
    """Check whether `msgstr` includes the official/project Japanese translation for glossary terms in `msgid`."""
    if not msgid or not msgstr:
        return []
    stripped_src = msgid.strip()
    if stripped_src.startswith(("http://", "https://")) and " " not in stripped_src:
        return []

    combined_src = f"{msgid}\n{msgid_plural}" if msgid_plural else msgid
    db_str = str(db_path) if db_path else ""
    terms, prefilter = _get_checkable_glossary_and_prefilter(slug, db_str)
    if not terms or prefilter is None:
        return []

    clean_src = PH_STRIP_RE.sub(" ", TAG_AND_CODE_STRIP_RE.sub(" ", combined_src))
    if not prefilter.search(clean_src):
        return []

    matched = _match_terms_with_span_masking(combined_src, terms)

    target_clean = CODE_BLOCK_ONLY_RE.sub(" ", msgstr)
    target_lower = target_clean.lower()

    mismatches: list[GlossaryMismatch] = []
    for term in matched:
        expected = term.expected_variants
        if not expected:
            continue
        if any(
            (v.lower() in target_lower) if v.isascii() else (v in target_clean)
            for v in expected
        ):
            continue
        rule = (
            "W01_GLOSSARY_MISSING"
            if term.check_severity == "warning"
            else "R05_GLOSSARY_CHECK"
        )
        mismatches.append(
            GlossaryMismatch(
                severity=term.check_severity or "review",
                rule=rule,
                en=term.en,
                expected=expected,
                note=term.note,
            )
        )
    return mismatches


def glossary_stats(
    *,
    slug: str = "",
    db_path: Path | None = None,
) -> dict:
    """Return summary counts and SQLite source list for the active glossary."""
    from wpja.glossary_db import list_glossary_sources, resolve_glossary_db_path

    resolved = resolve_glossary_db_path(db_path)
    sources = list_glossary_sources(resolved)
    db_str = str(resolved)
    merged = get_merged_glossary(slug, db_str)
    locale_terms = _load_sqlite_scope_terms(db_str, "locale", "")
    project_terms = _load_sqlite_scope_terms(db_str, "project", slug) if slug else ()
    return {
        "db_path": str(resolved),
        "slug": slug,
        "locale_terms": len(locale_terms),
        "project_terms": len(project_terms),
        "curated_terms": len(EN_TO_JA_GLOSSARY),
        "merged_total_terms": len(merged),
        "strict_warning_terms": sum(1 for t in merged if t.check_severity == "warning"),
        "review_check_terms": sum(1 for t in merged if t.check_severity == "review"),
        "banned_ja_patterns": len(JA_BANNED_TERMS),
        "sources": sources,
    }
