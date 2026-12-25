"""Aspect-sliced review views for genuine multi-pass ("N回チェック") AI audits.

Instead of reading raw PO files sequentially from top to bottom on every pass,
`wpja review --aspect <aspect>` extracts focused, deduplicated slices so each AI
review pass examines a distinct dimension side-by-side:
- `ui`: Short UI labels, buttons, menu items (check 「」 quoting, consistency, `View`->表示)
- `changelog`: Changelog entries (check concise 体言止め and verb patterns)
- `faq`: FAQ headers (` ?`) and answers (`はい。` / polite form)
- `long`: Long prose paragraphs & notices (check naturalness, passive voice, subject-predicate)
- `terms`: Domain-specific recurring English noun matrix across all translated strings
"""

from __future__ import annotations

import re
from pathlib import Path

from wpja.cst import PODocument, POEntry

STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "this", "that", "from", "your", "you", "are",
        "not", "can", "will", "all", "has", "have", "was", "were", "when", "into",
        "use", "used", "using", "only", "more", "than", "also", "any", "new", "one",
        "two", "may", "out", "how", "who", "what", "where", "which", "after", "before",
        "please", "click", "here", "http", "https", "www", "org", "com", "wordpress",
        "plugin", "plugins", "page", "pages", "post", "posts", "site", "sites",
    }
)
EN_WORD_RE = re.compile(r"\b[A-Za-z][A-Za-z-]{2,}\b")


def _entry_record(path: Path, entry: POEntry) -> dict:
    rec: dict = {
        "id": entry.entry_id,
        "file": path.name,
        "line": entry.linenum,
        "msgid": entry.msgid,
        "msgstr": entry.primary_msgstr,
    }
    if entry.msgctxt:
        rec["msgctxt"] = entry.msgctxt
    if entry.extracted_comments:
        rec["comment"] = " | ".join(entry.extracted_comments)
    return rec


def build_aspect_slice(
    docs: list[tuple[Path, PODocument]],
    aspect: str,
    *,
    limit: int = 80,
) -> dict:
    """Return a structured review packet tailored to `aspect`."""
    deduped: list[tuple[Path, POEntry]] = []
    seen_ids: set[str] = set()
    for path, doc in docs:
        for entry in doc.entries:
            if not entry.primary_msgstr or entry.entry_id in seen_ids:
                continue
            seen_ids.add(entry.entry_id)
            deduped.append((path, entry))

    if aspect == "ui":
        items = [
            _entry_record(p, e)
            for p, e in deduped
            if len(e.msgid) <= 45 and "\n" not in e.msgid and "changelog" not in " ".join(e.extracted_comments).lower()
        ]
        guidance = "ボタン・メニュー・短いラベルの一覧。動詞終わりの統一（ボタンは「する」省略）、メニュー参照の「」囲み、View→表示を確認してください。"
    elif aspect == "changelog":
        items = [
            _entry_record(p, e)
            for p, e in deduped
            if "changelog" in " ".join(e.extracted_comments).lower()
        ]
        guidance = "変更履歴の一覧。簡潔な体言止め（〜を修正、〜を追加、〜のサポートを確認）、句点の有無の統一を確認してください。"
    elif aspect == "faq":
        items = [
            _entry_record(p, e)
            for p, e in deduped
            if "faq" in " ".join(e.extracted_comments).lower()
        ]
        guidance = "FAQ 見出しと回答の一覧。見出し末尾の「 ?」、回答のできるだけ自然なです/ます調、Yes/No 冒頭の「はい。」「いいえ。」を確認してください。"
    elif aspect == "long":
        items = [
            _entry_record(p, e)
            for p, e in sorted(deduped, key=lambda pair: len(pair[1].msgid), reverse=True)
            if len(e.msgid) >= 90
        ]
        guidance = "長文説明・通知メッセージの一覧。不自然な受動態、「あなた」、主語と述語のねじれ（〜が重要です）、修飾語の掛かり先を確認してください。"
    elif aspect == "terms":
        return _build_term_consistency_matrix(deduped, limit=limit)
    else:
        raise ValueError(f"Unknown review aspect: {aspect}")

    total = len(items)
    shown = items if limit <= 0 else items[:limit]
    return {
        "aspect": aspect,
        "guidance": guidance,
        "total": total,
        "shown": len(shown),
        "entries": shown,
    }


def _build_term_consistency_matrix(
    deduped: list[tuple[Path, POEntry]],
    *,
    limit: int = 30,
) -> dict:
    """Group recurring domain nouns across the plugin to expose subtle terminology drift."""
    buckets: dict[str, list[dict]] = {}
    for path, entry in deduped:
        words = {
            w.lower()
            for w in EN_WORD_RE.findall(entry.msgid)
            if len(w) >= 4 and w.lower() not in STOPWORDS
        }
        for word in words:
            buckets.setdefault(word, []).append(
                {
                    "id": entry.entry_id,
                    "file": path.name,
                    "line": entry.linenum,
                    "msgid": entry.msgid[:90],
                    "msgstr": entry.primary_msgstr[:90],
                }
            )

    # Sort by frequency ( focus on recurring plugin concepts appearing 3..25 times )
    recurring = [
        {"term": term, "count": len(occ), "samples": occ[:6]}
        for term, occ in buckets.items()
        if 3 <= len(occ) <= 40
    ]
    recurring.sort(key=lambda item: item["count"], reverse=True)
    shown = recurring if limit <= 0 else recurring[:limit]
    return {
        "aspect": "terms",
        "guidance": "プラグイン内で頻出する英語語彙ごとの訳例サンプル。同じ概念に異なる訳語（例: 連携/統合、トークン/キー、パネル/サイドバー）が混在していないか確認してください。",
        "total": len(recurring),
        "shown": len(shown),
        "terms": shown,
    }
