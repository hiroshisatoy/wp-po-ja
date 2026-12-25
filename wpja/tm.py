"""Local Translation Memory (TM) engine for exact and similar English->Japanese matches.

Indexes existing non-fuzzy translations across:
1. Current target PO files (`stable` prioritized over `stable-readme` / `dev`).
2. Canonical PO files in `--po-dir` (`po/`).
3. Any additional directories provided via `--tm-dir` or `WPJA_TM_DIR`.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from wpja.cst import EntryKey, PODocument, parse_po_file

FILTERED_PO_RE = re.compile(
    r"-(?:untranslated|waiting|fuzzy|warnings|changesrequested|current)(?:-[a-z_]+)?\.po$"
    r"|-[a-z_]+-(?:untranslated|waiting|fuzzy|warnings|changesrequested|current)\.po$"
)
WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")


def is_canonical_po(path: Path) -> bool:
    if path.suffix != ".po":
        return False
    return not bool(FILTERED_PO_RE.search(path.name))


def _project_priority(filename: str) -> int:
    """Lower number = higher priority (`stable` code PO wins over `readme` or `dev`)."""
    if "-stable-ja.po" in filename:
        return 0
    if "-stable-readme-ja.po" in filename:
        return 1
    if "-dev-ja.po" in filename:
        return 2
    if "-dev-readme-ja.po" in filename:
        return 3
    return 4


def _tokenize_en(text: str) -> frozenset[str]:
    return frozenset(t for t in WORD_TOKEN_RE.findall(text.lower()) if len(t) >= 2)


@dataclass(frozen=True)
class TMMatch:
    msgstr: str
    source: str
    msgid: str = ""
    score: float = 1.0


class TranslationMemory:
    """In-memory exact and token-Jaccard translation memory."""

    def __init__(self) -> None:
        self._exact: dict[EntryKey, list[tuple[int, str, str]]] = {}
        self._by_msgid: dict[str, list[tuple[int, str, str]]] = {}
        self._similarity_corpus: list[tuple[frozenset[str], str, str, str]] = []
        self._seen_sim_msgids: set[str] = set()

    def add_document(self, doc: PODocument, source_name: str, *, local_plugin: bool = False) -> None:
        prio = (-10 if local_plugin else 0) + _project_priority(source_name)
        nplurals = doc.nplurals
        for entry in doc.entries:
            if not entry.is_translated(nplurals):
                continue
            text = entry.primary_msgstr
            if not text:
                continue
            rec = (prio, text, source_name)
            bucket = self._exact.setdefault(entry.key, [])
            if not any(t == text and s == source_name for _, t, s in bucket):
                bucket.append(rec)
                bucket.sort(key=lambda item: item[0])

            m_bucket = self._by_msgid.setdefault(entry.msgid, [])
            if not any(t == text and s == source_name for _, t, s in m_bucket):
                m_bucket.append(rec)
                m_bucket.sort(key=lambda item: item[0])

            # Keep similarity index compact and high-signal (prefer local plugin + reasonable lengths)
            if (local_plugin or len(self._similarity_corpus) < 5000) and (
                entry.msgid not in self._seen_sim_msgids and 8 <= len(entry.msgid) <= 300
            ):
                tokens = _tokenize_en(entry.msgid)
                if len(tokens) >= 2:
                    self._seen_sim_msgids.add(entry.msgid)
                    self._similarity_corpus.append((tokens, entry.msgid, text, source_name))

    def lookup_exact(self, key: EntryKey, *, exclude_sources: set[str] | None = None) -> list[TMMatch]:
        excluded = exclude_sources or set()
        results: list[TMMatch] = []
        seen_texts: set[str] = set()
        for _, text, src in self._exact.get(key, []):
            if src in excluded or text in seen_texts:
                continue
            seen_texts.add(text)
            results.append(TMMatch(msgstr=text, source=src, msgid=key[1], score=1.0))
        if not results:
            for _, text, src in self._by_msgid.get(key[1], []):
                if src in excluded or text in seen_texts:
                    continue
                seen_texts.add(text)
                results.append(TMMatch(msgstr=text, source=src, msgid=key[1], score=0.95))
        return results[:3]

    def lookup_similar(
        self,
        msgid: str,
        *,
        min_score: float = 0.5,
        limit: int = 2,
    ) -> list[TMMatch]:
        q_tokens = _tokenize_en(msgid)
        if len(q_tokens) < 3:
            return []
        q_len = len(q_tokens)
        scored: list[tuple[float, str, str, str]] = []
        for c_tokens, c_msgid, c_msgstr, c_src in self._similarity_corpus:
            if c_msgid == msgid:
                continue
            # Fast length bound filter before set intersection
            c_len = len(c_tokens)
            if min(q_len, c_len) / max(q_len, c_len) < min_score:
                continue
            inter = len(q_tokens & c_tokens)
            if not inter:
                continue
            score = inter / (q_len + c_len - inter)
            if score >= min_score:
                scored.append((score, c_msgid, c_msgstr, c_src))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            TMMatch(msgstr=msgstr, source=src, msgid=c_msgid, score=round(sc, 2))
            for sc, c_msgid, msgstr, src in scored[:limit]
        ]


def build_tm(
    target_docs: list[tuple[Path, PODocument]],
    po_dir: Path | None = None,
    extra_tm_dirs: list[Path] | None = None,
) -> TranslationMemory:
    """Build a TranslationMemory from target POs, `po_dir`, and optional `extra_tm_dirs` / `WPJA_TM_DIR`."""
    tm = TranslationMemory()
    loaded_paths: set[Path] = set()

    # 1. Target plugin POs first (highest priority, `stable` sorted ahead of `readme`)
    for path, doc in sorted(target_docs, key=lambda pair: _project_priority(pair[0].name)):
        loaded_paths.add(path.resolve())
        tm.add_document(doc, path.name, local_plugin=True)

    # 2. Scan candidate directories
    dirs: list[Path] = []
    if po_dir and po_dir.is_dir():
        dirs.append(po_dir)
    if extra_tm_dirs:
        dirs.extend(d for d in extra_tm_dirs if d.is_dir())
    env_dirs = os.environ.get("WPJA_TM_DIR", "")
    if env_dirs:
        for raw in env_dirs.split(os.pathsep):
            if raw.strip() and Path(raw.strip()).is_dir():
                dirs.append(Path(raw.strip()))

    for directory in dirs:
        for po_path in sorted(directory.glob("*.po")):
            resolved = po_path.resolve()
            if resolved in loaded_paths or not is_canonical_po(po_path):
                continue
            loaded_paths.add(resolved)
            try:
                doc = parse_po_file(po_path)
            except (OSError, ValueError):
                continue
            tm.add_document(doc, po_path.name, local_plugin=False)

    return tm
