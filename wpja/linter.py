"""3-tier Japanese WordPress PO lint engine and safe prose auto-normalizer.

Tiers:
- Tier 0 (`normalize_prose`): Deterministic, context-free cleanup outside code/HTML/URLs
  (e.g. fullwidth wave tilde `～` -> `〜`, ideographic space -> halfwidth, space before `。`).
- Tier 1 (`error`): Hard structural/guideline blockers (placeholders, HTML tags, extra
  plural forms, fullwidth ASCII alphanumerics/symbols, untranslated entries in full audit).
- Tier 2 (`warning`): Clear WordPress Japanese style guide & glossary violations.
- Tier 3 (`review`): Context-dependent stylistic / naturalness candidates for AI review.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path

from wpja.cst import EntryKey, PODocument, POEntry
from wpja.glossary import JA_BANNED_TERMS, check_glossary_compliance
from wpja.glossary_db import infer_project_slug_from_filename

PH_RE = re.compile(r"%(?:\d+\$)?[sdifuxX]|%hash%|\{\{[^}]+\}\}")
HTML_TAG_RE = re.compile(r"</?([a-zA-Z][a-zA-Z0-9-]*)[^>]*>")
HREF_RE = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*(['"])(.*?)\1""", re.IGNORECASE | re.DOTALL
)

PROTECTED_SPAN_RE = re.compile(
    r"<code\b[^>]*>.*?</code>"
    r"|<pre\b[^>]*>.*?</pre>"
    r"|`[^`]*`"
    r"|<[^>]*>"
    r"|https?://[^\s<>\"'ぁ-ゖァ-ヺ一-鿿]+"
    r"|\b[A-Za-z][A-Za-z0-9_-]*(?::[A-Za-z][A-Za-z0-9_-]*)+\b",
    re.DOTALL | re.IGNORECASE,
)

JAPANESE_CHARS = r"ぁ-ゖァ-ヺー一-鿿々〆ヵヶ"

# ASCII-compatible fullwidth characters (U+FF01..U+FF60, U+FFE0..U+FFE6) + ideographic space (U+3000).
# Excludes Japanese punctuation (。、「」) and wave dash 〜 (U+301C).
FULLWIDTH_PAT = re.compile(r"[\uFF01-\uFF60\uFFE0-\uFFE6\u3000]")

PUNCT_RULES: tuple[tuple[str, str, re.Pattern[str], str], ...] = (
    (
        "W02_ASCII_PUNCT",
        "1-1 日本語文中の半角句読点",
        re.compile(rf"(?<=[{JAPANESE_CHARS}])[.,]|[.,](?=[{JAPANESE_CHARS}])"),
        "全角の「、」「。」を使用",
    ),
    (
        "W02_QMARK_SPACE",
        "1-2/1-4 疑問符・感嘆符の前のスペース不足",
        re.compile(rf"(?<=[{JAPANESE_CHARS}])[?!]"),
        "? や ! の前に半角スペース1字を入れる (例: ですか ?)",
    ),
    (
        "W02_JP_PUNCT_SPACE",
        "1-4 句読点・かぎ括弧前後の不要スペース",
        re.compile(r"[ \t]+[。、。「」『』]|[。、。「」『』][ \t]+"),
        "「」『』、。の前後にスペースを入れない",
    ),
    (
        "W02_PAREN_OUTER_SPACE",
        "1-5 丸括弧と日本語の境界スペース不足",
        re.compile(rf"(?<=[{JAPANESE_CHARS}])\(|\)(?=[{JAPANESE_CHARS}])"),
        "丸括弧の外側（文章との境界）に半角スペース1字を入れる",
    ),
    (
        "W02_PAREN_INNER_SPACE",
        "1-6 丸括弧内側の不要パディングスペース",
        re.compile(r"\([ \t]+|[ \t]+\)"),
        "(例: A) のように括弧内側のスペースを削除",
    ),
    (
        "W02_PAREN_PERIOD_INSIDE",
        "1-7/1-8 括弧内末尾の句点",
        re.compile(r"。\)"),
        "文末括弧の句点は括弧の外に出す: )。",
    ),
    (
        "W02_ASCII_TILDE_RANGE",
        "範囲表現の ASCII チルダ (~)",
        re.compile(rf"(?:[\d%％]|[{JAPANESE_CHARS}])[ \t]*~[ \t]*(?:[\d%％]|[{JAPANESE_CHARS}])"),
        "波ダッシュ「〜」(U+301C) を使用",
    ),
)

NUMBER_UNIT_SPACE_PAT = re.compile(
    r"(?:\d|%(?:\d+\$)?[disu])[ \t\u3000]+"
    r"(?:時間|分|秒|日|週|か月|ヶ月|年|件|個|人|回|文字|バイト|グループ|種)"
)
HASH_PARTICLE_SPACE_PAT = re.compile(
    r"#(?:\d+|%(?:\d+\$)?[ds])[ \t]+"
    r"(?:の|に|を|へ|と|から|まで|より|で|や|か|が|は|も)(?![ぁ-ゖ])"
)
COLON_SPACE_PAT = re.compile(
    rf"[ \t]+:(?!:)|(?<!:):(?!:)(?=[{JAPANESE_CHARS}A-Za-z])"
)
HYPHENATED_ASCII_RE = re.compile(r"\b[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+\b")
MISSING_EN_JA_SPACE_PAT = re.compile(
    rf"(?P<left>[A-Za-z])(?P<right>[{JAPANESE_CHARS}])|"
    rf"(?P<jp>[{JAPANESE_CHARS}])(?P<latin>[A-Za-z])"
)
KATAKANA_SPACE_PAT = re.compile(r"[ァ-ヺー]+[ \t]+[ァ-ヺー]+")
BAD_VIEW_PAT = re.compile(r"閲覧|を見る|参照する")
CHANGELOG_POLITE_PAT = re.compile(r"(?:です|ます|ました|でした)。?\s*$")
COMMA_LIST_COMMENT_RE = re.compile(r"comma[- ]separated|separated by commas", re.IGNORECASE)

NATURAL_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"をどこかに保存が重要|(?<=[ァ-ヺー一-鿿])が重要です"),
        "主語節が名詞直結になっていないか確認 (「〜することが重要です」)",
    ),
    (re.compile(r"使用されます"), "可能なら能動態または自然な表現を検討 (3-1)"),
    (re.compile(r"有効化にすると|無効化にすると"), "「有効化すると」または「有効にすると」"),
    (re.compile(r"URL[ \t]*値"), "冗長な「値」を省略して「URL」にする"),
    (re.compile(r"製品(?!名)"), "WooCommerce 文脈なら「商品」、一般文脈か確認"),
    (re.compile(r"保護し。|通知し。"), "連用形止め + 句点の崩れ"),
    (
        re.compile(r"を削除されました|を追加されました|を更新されました|を保存されました"),
        "助詞「を」と受動態のねじれ (「〜しました」または「〜が…されました」)",
    ),
)

SEVERITY_RANK = {"error": 0, "warning": 1, "review": 2}


@dataclass(frozen=True)
class Diagnostic:
    """Structured audit diagnostic for both AI agents and CLI human output."""

    severity: str  # "error" | "warning" | "review"
    rule: str
    file: str
    line: int
    entry_id: str
    msgctxt: str
    field: str
    message: str
    msgid: str
    msgstr: str
    suggestion: str = ""

    def to_dict(self) -> dict:
        data = asdict(self)
        if not self.msgctxt:
            del data["msgctxt"]
        if not self.suggestion:
            del data["suggestion"]
        return data

    def format_line(self) -> str:
        ctx = f" [{self.msgctxt}]" if self.msgctxt else ""
        loc = f"{self.file}:{self.line}" if self.line else self.file
        sug = f" -> 推奨: {self.suggestion}" if self.suggestion else ""
        mid = self.msgid if len(self.msgid) <= 65 else self.msgid[:65] + "…"
        mstr = self.msgstr if len(self.msgstr) <= 55 else self.msgstr[:55] + "…"
        base = f"[{self.severity.upper()}] {self.rule} {loc} ({self.entry_id}){ctx} {self.field}: {self.message}{sug}"
        if self.msgstr:
            return f"{base} | msgstr={mstr!r} | msgid={mid!r}"
        return f"{base} | msgid={mid!r}"


def prose_only(text: str) -> str:
    """Mask HTML tags, code spans, URLs, and colon-delimited tokens with newlines."""
    return PROTECTED_SPAN_RE.sub("\n", text)


def normalize_translation(msgid: str, msgstr: str) -> str:
    """Tier-0 safe deterministic prose normalization outside protected code/HTML/URL spans."""
    if not msgstr:
        return msgstr

    chunks: list[str] = []
    cursor = 0
    for match in PROTECTED_SPAN_RE.finditer(msgstr):
        if match.start() > cursor:
            chunks.append(_normalize_prose_segment(msgstr[cursor : match.start()]))
        chunks.append(match.group(0))
        cursor = match.end()
    if cursor < len(msgstr):
        chunks.append(_normalize_prose_segment(msgstr[cursor:]))

    out = "".join(chunks)
    if not msgid.startswith((" ", "\t")):
        out = out.lstrip(" \t")
    if not msgid.endswith((" ", "\t")):
        out = out.rstrip(" \t")
    return out


def _normalize_prose_segment(seg: str) -> str:
    seg = seg.replace("\uff5e", "〜")  # Fullwidth tilde ～ -> wave dash 〜 (U+301C)
    seg = seg.replace("\u3000", " ")  # Ideographic space -> halfwidth space
    seg = re.sub(r"[ \t]+([。、])", r"\1", seg)  # Space immediately before 。 or 、
    return seg


def check_placeholders(msgid: str, msgstr: str, msgid_plural: str = "") -> tuple[list[str], list[str]] | None:
    if not msgstr:
        return None
    combined = f"{msgid}\0{msgid_plural}" if msgid_plural else msgid
    expected = PH_RE.findall(combined)
    actual = PH_RE.findall(msgstr)
    if msgid_plural:
        mismatch = sorted(set(expected)) != sorted(set(actual))
    else:
        mismatch = sorted(expected) != sorted(actual)
    if mismatch and not (msgid_plural and not expected and actual == ["%d"]):
        return sorted(expected), sorted(actual)
    return None


def check_html_tags(msgid: str, msgstr: str) -> tuple[list[str], list[str]] | None:
    if not msgstr:
        return None
    mt = [t.lower() for t in HTML_TAG_RE.findall(msgid)]
    st = [t.lower() for t in HTML_TAG_RE.findall(msgstr)]
    if mt and mt != st:
        return mt, st
    return None


def _ascii_token_at(text: str, index: int) -> str:
    for m in HYPHENATED_ASCII_RE.finditer(text):
        if m.start() <= index < m.end():
            return m.group(0)
    return ""


def lint_entry(
    entry: POEntry,
    *,
    file_name: str,
    nplurals: int = 1,
    check_untranslated: bool = True,
    project_slug: str = "",
) -> list[Diagnostic]:
    """Run Tier 1 (error), Tier 2 (warning), and Tier 3 (review) checks on a single POEntry."""
    diags: list[Diagnostic] = []

    def _emit(
        severity: str,
        rule: str,
        field: str,
        message: str,
        msgstr_val: str,
        suggestion: str = "",
    ) -> None:
        diags.append(
            Diagnostic(
                severity=severity,
                rule=rule,
                file=file_name,
                line=entry.linenum,
                entry_id=entry.entry_id,
                msgctxt=entry.msgctxt,
                field=field,
                message=message,
                msgid=entry.msgid,
                msgstr=msgstr_val,
                suggestion=suggestion,
            )
        )

    # Check extra plural indices (e.g. msgstr[1] in Japanese nplurals=1)
    if entry.is_plural:
        extra = [idx for idx in entry.msgstr_plural if idx >= nplurals]
        if extra:
            _emit(
                "error",
                "E03_EXTRA_PLURAL",
                f"msgstr[{extra[0]}]",
                f"nplurals={nplurals} に対して余分な複数形欄 {[f'msgstr[{i}]' for i in sorted(extra)]}",
                entry.primary_msgstr,
                "日本語 PO (nplurals=1) では msgstr[0] のみを使用",
            )

    if not entry.is_translated(nplurals):
        if check_untranslated:
            label = "fuzzy エントリ" if entry.is_fuzzy else "未翻訳エントリ"
            prio = f" [priority:{entry.priority}]" if entry.priority != "normal" else ""
            _emit("error", "E05_UNTRANSLATED", "msgstr", f"{label}{prio}", entry.primary_msgstr)
        if not entry.primary_msgstr:
            return diags

    comments_joined = "\n".join((*entry.extracted_comments, *entry.translator_comments)).lower()
    is_comma_list = bool(
        COMMA_LIST_COMMENT_RE.search(comments_joined)
        or COMMA_LIST_COMMENT_RE.search(entry.msgctxt)
    )

    for field, text in entry.all_translations():
        if not text:
            continue

        # Tier 1: Placeholders
        ph_diff = check_placeholders(entry.msgid, text, entry.msgid_plural)
        if ph_diff:
            exp, act = ph_diff
            _emit(
                "error",
                "E01_PLACEHOLDER",
                field,
                f"プレースホルダー不一致: 原文={exp} != 訳文={act}",
                text,
            )

        # Tier 1: HTML tags & broken escaping
        tag_diff = check_html_tags(entry.msgid, text)
        if tag_diff:
            mt, st = tag_diff
            _emit(
                "error",
                "E02_HTML_TAG",
                field,
                f"HTML タグ不一致: 原文={mt} != 訳文={st}",
                text,
            )
        if "<ahref" in text or '\\"' in text:
            _emit(
                "error",
                "E02_BROKEN_MARKUP",
                field,
                "リンク属性崩れ (<ahref) または過剰バックスラッシュエスケープ (\\\")",
                text,
            )

        # Tier 2: href URL changes
        src_hrefs = [u for _, u in HREF_RE.findall(entry.msgid)]
        dst_hrefs = [u for _, u in HREF_RE.findall(text)]
        if src_hrefs and dst_hrefs and sorted(src_hrefs) != sorted(dst_hrefs):
            _emit(
                "warning",
                "W04_HREF_CHANGED",
                field,
                f"リンク先 URL の変更: {src_hrefs} -> {dst_hrefs}",
                text,
                "明確な日本語公式ページがある場合以外は原文 URL を維持",
            )

        prose = prose_only(text)

        # Tier 1: Fullwidth ASCII alphanumerics/symbols & ideographic space
        fw_chars = sorted(set(FULLWIDTH_PAT.findall(prose)))
        if fw_chars:
            detail = ", ".join(f"{ch!r} (U+{ord(ch):04X})" for ch in fw_chars)
            _emit(
                "error",
                "E04_FULLWIDTH",
                field,
                f"1-2 全角英数字・記号・全角スペース: {detail}",
                text,
                "半角英数記号（範囲は波ダッシュ 〜 U+301C）に修正",
            )

        # Tier 2: Leading / trailing whitespace mismatch
        if text[0] in (" ", "\t") and not entry.msgid.startswith((" ", "\t")):
            _emit("warning", "W03_LEADING_SPACE", field, "1-4 原文にない先頭スペース", text)
        if text[-1] in (" ", "\t") and not entry.msgid.endswith((" ", "\t")):
            _emit("warning", "W03_TRAILING_SPACE", field, "1-4 原文にない末尾スペース", text)

        # Tier 2: Punctuation rules
        for rule_id, rule_desc, pat, sug in PUNCT_RULES:
            for m in pat.finditer(prose):
                if rule_id == "W02_ASCII_PUNCT" and m.group() == "," and is_comma_list:
                    continue
                _emit("warning", rule_id, field, f"{rule_desc}: {m.group()!r}", text, sug)

        # Tier 2: Spacing rules (numbers, #%d, colons, ASCII<->JP boundaries)
        for m in NUMBER_UNIT_SPACE_PAT.finditer(prose):
            _emit(
                "warning",
                "W03_NUMBER_UNIT_SPACE",
                field,
                f"1-9 数字・プレースホルダーと単位の間の不要スペース: {m.group()!r}",
                text,
                "スペースを詰める (例: 1件, %d文字)",
            )
        for m in HASH_PARTICLE_SPACE_PAT.finditer(text):
            _emit(
                "warning",
                "W03_HASH_SPACE",
                field,
                f"1-9 番号記号 (#) と助詞の間の不要スペース: {m.group()!r}",
                text,
                "スペースを詰める (例: PR #%dの)",
            )
        for m in COLON_SPACE_PAT.finditer(prose):
            _emit(
                "warning",
                "W03_COLON_SPACE",
                field,
                f"1-4 コロン前後のスペース違反: {m.group()!r}",
                text,
                "コロンの前はスペースなし、後ろは半角スペース1字",
            )

        prose_no_ph = PH_RE.sub("\n", prose).replace("eコマース", "\n")
        for m in MISSING_EN_JA_SPACE_PAT.finditer(prose_no_ph):
            start, end = m.span()
            ascii_idx = start if m.group("left") else end - 1
            token = _ascii_token_at(prose_no_ph, ascii_idx)
            label = f"{m.group()!r} ({token})" if token else repr(m.group())
            _emit(
                "warning",
                "W03_EN_JA_SPACE",
                field,
                f"1-4 英字と日本語の間のスペース不足: {label}",
                text,
                "半角スペース1字を入れる",
            )

        # Tier 2 & Tier 3: Glossary & discouraged terms (JA surface patterns)
        banned_suggestions: set[str] = set()
        for pat, sug, sev in JA_BANNED_TERMS:
            for m in pat.finditer(prose):
                rule_code = "W01_GLOSSARY" if sev == "warning" else "R04_TERM_REVIEW"
                banned_suggestions.add(sug)
                _emit(sev, rule_code, field, f"用語・表記チェック: {m.group()!r}", text, sug)

        # Tier 2 & Tier 3: Source-to-target (msgid x msgstr) official glossary compliance
        is_metadata_name = any(
            marker in comments_joined
            for marker in ("plugin name", "theme name", "author of the plugin", "author uri")
        )
        if not is_metadata_name:
            effective_slug = project_slug or infer_project_slug_from_filename(file_name)
            for gm in check_glossary_compliance(
                entry.msgid,
                text,
                entry.msgid_plural,
                slug=effective_slug,
            ):
                # Avoid duplicate warning if JA_BANNED_TERMS already suggested the same term
                if any(exp in banned_suggestions for exp in gm.expected):
                    continue
                expected_str = " / ".join(gm.expected)
                note_suffix = f" ({gm.note})" if gm.note else ""
                _emit(
                    gm.severity,
                    gm.rule,
                    field,
                    f"用語集チェック: 原文 {gm.en!r} に対応する公式訳が見つかりません",
                    text,
                    f"{expected_str}{note_suffix}",
                )

        # Tier 2: UI `View` rule (3-2)
        if re.match(r"View\b", entry.msgid) and BAD_VIEW_PAT.search(text) and "表示" not in text:
            _emit("warning", "W06_UI_VIEW", field, "3-2 View の訳語違反", text, "「〜を表示」を使用")

        # Tier 3: Katakana spacing (review candidate, do not auto-delete proper names)
        for m in KATAKANA_SPACE_PAT.finditer(prose):
            _emit(
                "review",
                "R01_KATAKANA_SPACE",
                field,
                f"カタカナ語間のスペース (人名・固有名詞以外は連結): {m.group()!r}",
                text,
            )

        # Tier 3: Changelog & FAQ comment-based style checks
        if "changelog" in comments_joined and CHANGELOG_POLITE_PAT.search(text):
            _emit(
                "review",
                "R02_CHANGELOG_STYLE",
                field,
                "変更履歴にです/ます調が混入",
                text,
                "簡潔な体言止め (例: 〜を修正, 〜を追加)",
            )
        if (
            "faq header" in comments_joined
            and entry.msgid.rstrip().endswith("?")
            and not text.rstrip().endswith(" ?")
        ):
            _emit(
                "review",
                "R03_FAQ_HEADER",
                field,
                "FAQ 見出しの末尾スタイル",
                text,
                "疑問文 + 半角スペース + ? (例: 動作しますか ?)",
            )

        # Tier 3: Naturalness / literal translation patterns
        for pat, hint in NATURAL_RULES:
            for m in pat.finditer(prose):
                _emit("review", "R04_NATURALNESS", field, f"直訳・自然さ確認: {m.group()!r}", text, hint)

    return diags


def lint_documents(
    docs: list[tuple[Path, PODocument]],
    *,
    changed_keys_by_file: dict[str, set[EntryKey]] | None = None,
    check_untranslated: bool = True,
) -> list[Diagnostic]:
    """Run full lint across multiple PO documents, including cross-file consistency (`W05`)."""
    all_diags: list[Diagnostic] = []
    by_key: dict[EntryKey, list[tuple[Path, POEntry, str]]] = {}

    for path, doc in docs:
        allowed = (
            changed_keys_by_file.get(str(path))
            if changed_keys_by_file is not None
            else None
        )
        nplurals = doc.nplurals
        for entry in doc.entries:
            if entry.is_translated(nplurals) and entry.primary_msgstr:
                by_key.setdefault(entry.key, []).append((path, entry, entry.primary_msgstr))
            if allowed is not None and entry.key not in allowed:
                continue
            all_diags.extend(
                lint_entry(
                    entry,
                    file_name=path.name,
                    nplurals=nplurals,
                    check_untranslated=check_untranslated,
                )
            )

    # Cross-file drift check (W05_CROSS_FILE_DRIFT) across stable / readme / dev
    for key, occurrences in by_key.items():
        distinct = {val for _, _, val in occurrences}
        if len(distinct) <= 1:
            continue
        if changed_keys_by_file is not None and not any(
            key in changed_keys_by_file.get(str(p), set()) for p, _, _ in occurrences
        ):
            continue
        # Prefer `stable` code PO as canonical reference
        canonical_sorted = sorted(
            occurrences,
            key=lambda item: (0 if "-stable-ja.po" in item[0].name else 1, item[0].name),
        )
        canon_path, canon_entry, canon_val = canonical_sorted[0]
        summary = ", ".join(f"{p.name}:{e.linenum}={v!r}" for p, e, v in canonical_sorted)
        all_diags.append(
            Diagnostic(
                severity="warning",
                rule="W05_CROSS_FILE_DRIFT",
                file=canon_path.name,
                line=canon_entry.linenum,
                entry_id=canon_entry.entry_id,
                msgctxt=canon_entry.msgctxt,
                field="msgstr",
                message=f"ファイル間で同一原文の訳語が不統一: {summary}",
                msgid=canon_entry.msgid,
                msgstr=canon_val,
                suggestion=f"{canon_path.name} の訳 {canon_val!r} を基準に統一",
            )
        )

    all_diags.sort(key=lambda d: (SEVERITY_RANK.get(d.severity, 9), d.file, d.line, d.rule))
    return all_diags
