"""Zero-dependency lossless Concrete Syntax Tree (CST) parser for GNU gettext PO files.

Guarantees by construction that headers, comments, flags, `msgctxt`, `msgid`,
and `msgid_plural` can never be mutated when updating translations: only the
exact character spans of non-header `msgstr` / `msgstr[n]` blocks are writable.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

KEYWORD_RE = re.compile(
    r"^(msgctxt|msgid_plural|msgid|msgstr(?:\[\d+\])?)[ \t]+(\".*\")[ \t]*$"
)
CONTINUATION_RE = re.compile(r"^[ \t]*(\".*\")[ \t]*$")
PLURAL_FIELD_RE = re.compile(r"^msgstr\[(\d+)\]$")
ESCAPE_RE = re.compile(r"\\([\\\"'abfnrtv]|[0-7]{1,3}|x[0-9a-fA-F]{2})")
MSGSTR_START_RE = re.compile(r'^msgstr(?:\[\d+\])?[ \t]+"')

ESCAPE_MAP = {
    "\\": "\\",
    '"': '"',
    "'": "'",
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}

EntryKey = tuple[str, str, str]  # (msgctxt, msgid, msgid_plural)


def compute_entry_id(msgctxt: str, msgid: str, msgid_plural: str = "") -> str:
    """Deterministic 8-hex-char ID shared across all PO files with identical source."""
    raw = f"{msgctxt}\0{msgid}\0{msgid_plural}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:8]


def unescape_po_string(literal: str) -> str:
    """Decode a double-quoted PO string literal."""
    stripped = literal.strip()
    if len(stripped) < 2 or stripped[0] != '"' or stripped[-1] != '"':
        raise ValueError(f"Invalid PO string literal: {literal!r}")
    inner = stripped[1:-1]

    def _repl(match: re.Match[str]) -> str:
        seq = match.group(1)
        if seq in ESCAPE_MAP:
            return ESCAPE_MAP[seq]
        if seq.startswith("x"):
            return chr(int(seq[1:], 16))
        return chr(int(seq, 8))

    return ESCAPE_RE.sub(_repl, inner)


def encode_po_string(value: str) -> str:
    """Encode a Python string into a single double-quoted PO literal."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\t", "\\t")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'


def format_msgstr_block(field_name: str, value: str, newline: str = "\n") -> str:
    """Format a `msgstr` or `msgstr[n]` block cleanly using standard gettext multiline style."""
    if "\n" not in value:
        return f"{field_name} {encode_po_string(value)}{newline}"
    parts = value.split("\n")
    out = [f'{field_name} ""{newline}']
    for idx, part in enumerate(parts):
        is_last = idx == len(parts) - 1
        if is_last and part == "":
            break
        segment = part + ("\n" if not is_last else "")
        out.append(f"{encode_po_string(segment)}{newline}")
    return "".join(out)


def strip_non_header_msgstr(source: str) -> str:
    """Normalize all non-header msgstr blocks to empty `""` to verify source invariance."""
    norm_sep = "\r\n\r\n" if "\r\n\r\n" in source else "\n\n"
    header, sep, body = source.partition(norm_sep)
    if not sep:
        return source
    out: list[str] = []
    in_msgstr = False
    for line in body.splitlines(keepends=True):
        if MSGSTR_START_RE.match(line):
            ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            prefix = line.split('"', 1)[0]
            out.append(f'{prefix}""{ending}')
            in_msgstr = True
        elif in_msgstr and line.lstrip().startswith('"'):
            continue
        else:
            out.append(line)
            in_msgstr = False
    return header + sep + "".join(out)


@dataclass(frozen=True)
class POEntry:
    """Immutable representation of an active PO entry and its exact writable spans."""

    entry_id: str
    linenum: int
    msgctxt: str
    msgid: str
    msgid_plural: str
    msgstr: str
    msgstr_plural: dict[int, str]
    flags: tuple[str, ...]
    extracted_comments: tuple[str, ...]
    translator_comments: tuple[str, ...]
    references: tuple[str, ...]
    msgstr_spans: dict[str, tuple[int, int]]
    newline: str = "\n"
    block_span: tuple[int, int] = (0, 0)

    @property
    def key(self) -> EntryKey:
        return (self.msgctxt, self.msgid, self.msgid_plural)

    @property
    def is_plural(self) -> bool:
        return bool(self.msgid_plural)

    @property
    def is_fuzzy(self) -> bool:
        return "fuzzy" in self.flags

    @property
    def priority(self) -> str:
        for flag in self.flags:
            if flag.startswith("gp-priority:"):
                return flag.split(":", 1)[1].strip()
        return "normal"

    @property
    def primary_msgstr(self) -> str:
        if self.is_plural:
            return self.msgstr_plural.get(0, "")
        return self.msgstr

    def is_translated(self, nplurals: int = 1) -> bool:
        if self.is_fuzzy:
            return False
        if self.is_plural:
            return all(bool(self.msgstr_plural.get(i, "")) for i in range(nplurals))
        return bool(self.msgstr)

    def all_translations(self) -> list[tuple[str, str]]:
        if self.is_plural:
            return [
                (f"msgstr[{idx}]", val)
                for idx, val in sorted(self.msgstr_plural.items())
            ]
        return [("msgstr", self.msgstr)]


@dataclass
class PODocument:
    """Lossless PO document holding raw source text, metadata, and parsed active entries."""

    source: str
    metadata: dict[str, str]
    entries: list[POEntry]
    obsolete_count: int = 0
    path: Path | None = None
    header_span: tuple[int, int] = (0, 0)
    _by_id: dict[str, POEntry] = field(init=False, repr=False)
    _by_key: dict[EntryKey, POEntry] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._by_id = {}
        self._by_key = {}
        for entry in self.entries:
            self._by_id[entry.entry_id] = entry
            self._by_key[entry.key] = entry

    @property
    def nplurals(self) -> int:
        plural_forms = self.metadata.get("Plural-Forms", "")
        match = re.search(r"nplurals\s*=\s*(\d+)", plural_forms)
        return int(match.group(1)) if match else 1

    def get_by_id(self, entry_id: str) -> POEntry | None:
        return self._by_id.get(entry_id)

    def get_by_key(self, key: EntryKey) -> POEntry | None:
        return self._by_key.get(key)

    def extract_diff_po(
        self,
        base_doc: PODocument | None,
        *,
        only_new: bool = False,
    ) -> tuple[str, int, int]:
        """Build a lossless diff-only PO containing the original header plus changed entries.

        Returns `(po_text, newly_translated_count, modified_count)`.
        """
        nl = "\r\n" if "\r\n" in self.source else "\n"
        h_start, h_end = self.header_span
        header_raw = (
            self.source[h_start:h_end].rstrip("\r\n")
            if h_end > h_start
            else f'msgid ""{nl}msgstr ""{nl}"Content-Type: text/plain; charset=UTF-8\\n"{nl}'
        )

        selected_blocks: list[str] = []
        new_count = 0
        mod_count = 0
        cur_nplurals = self.nplurals
        base_nplurals = base_doc.nplurals if base_doc is not None else cur_nplurals

        for entry in self.entries:
            if not entry.is_translated(cur_nplurals):
                continue
            base_entry = base_doc.get_by_key(entry.key) if base_doc is not None else None
            if base_entry is None or not base_entry.is_translated(base_nplurals):
                new_count += 1
            else:
                if entry.all_translations() == base_entry.all_translations():
                    continue
                if only_new:
                    continue
                mod_count += 1

            b_start, b_end = entry.block_span
            if b_end > b_start:
                selected_blocks.append(self.source[b_start:b_end].rstrip("\r\n"))

        if not selected_blocks:
            return "", 0, 0
        diff_source = (nl + nl).join([header_raw, *selected_blocks]) + nl
        return diff_source, new_count, mod_count

    def extract_diff_entries(
        self,
        base_doc: PODocument | None,
        *,
        only_new: bool = False,
    ) -> tuple[list[dict], list[dict]]:
        """Return `(new_rows, modified_rows)` comparing this document against `base_doc`."""
        new_rows: list[dict] = []
        mod_rows: list[dict] = []
        cur_nplurals = self.nplurals
        base_nplurals = base_doc.nplurals if base_doc is not None else cur_nplurals

        def _render_trans(entry: POEntry | None) -> str:
            if entry is None:
                return ""
            if entry.is_plural:
                forms = [entry.msgstr_plural.get(i, "") for i in sorted(entry.msgstr_plural)]
                if len(forms) <= 1:
                    return forms[0] if forms else ""
                return "\n".join(f"[{idx}] {val}" for idx, val in sorted(entry.msgstr_plural.items()))
            return entry.msgstr

        for entry in self.entries:
            if not entry.is_translated(cur_nplurals):
                continue
            base_entry = base_doc.get_by_key(entry.key) if base_doc is not None else None
            is_new = base_entry is None or not base_entry.is_translated(base_nplurals)
            if not is_new:
                if entry.all_translations() == base_entry.all_translations():
                    continue
                if only_new:
                    continue

            row = {
                "id": entry.entry_id,
                "msgctxt": entry.msgctxt,
                "msgid": entry.msgid,
                "msgid_plural": entry.msgid_plural,
                "before": "" if is_new else _render_trans(base_entry),
                "after": _render_trans(entry),
                "line": entry.linenum,
            }
            if is_new:
                new_rows.append(row)
            else:
                mod_rows.append(row)

        return new_rows, mod_rows

    def format_diff_markdown(
        self,
        base_doc: PODocument | None,
        *,
        only_new: bool = False,
        title: str | None = None,
        base_label: str | None = None,
    ) -> tuple[str, int, int]:
        """Render changed entries as GitHub-Flavored Markdown tables.

        Returns `(markdown_text, newly_translated_count, modified_count)`.
        """
        new_rows, mod_rows = self.extract_diff_entries(base_doc, only_new=only_new)
        if not new_rows and not mod_rows:
            return "", 0, 0

        def _cell(text: str) -> str:
            s = text.replace("\r\n", "\n").replace("\r", "\n")
            s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            s = s.replace("|", "\\|")
            s = s.replace("\n", "<br>")
            return s

        def _source_cell(row: dict) -> str:
            parts: list[str] = []
            if row["msgctxt"]:
                parts.append(f"[{row['msgctxt']}] {row['msgid']}")
            else:
                parts.append(row["msgid"])
            if row["msgid_plural"]:
                parts.append(f"(plural) {row['msgid_plural']}")
            return _cell("\n".join(parts))

        lines: list[str] = []
        total = len(new_rows) + len(mod_rows)
        if title:
            lines.append(f"## {title}")
            lines.append("")
        meta = f"計 {total} 件（新規 {len(new_rows)} / 修正 {len(mod_rows)}）"
        if base_label:
            meta += f" — 比較元: `{base_label}`"
        lines.append(meta)
        lines.append("")

        if new_rows:
            lines.append(f"### 新規翻訳（{len(new_rows)} 件）")
            lines.append("")
            lines.append("| # | ID | 原文 (`msgid`) | 訳文 (`msgstr`) |")
            lines.append("|---:|---|---|---|")
            for idx, row in enumerate(new_rows, 1):
                lines.append(
                    f"| {idx} | `{row['id']}` | {_source_cell(row)} | {_cell(row['after'])} |"
                )
            lines.append("")

        if mod_rows:
            lines.append(f"### 既存訳の修正（{len(mod_rows)} 件）")
            lines.append("")
            lines.append("| # | ID | 原文 (`msgid`) | 修正前 | 修正後 |")
            lines.append("|---:|---|---|---|---|")
            for idx, row in enumerate(mod_rows, 1):
                lines.append(
                    f"| {idx} | `{row['id']}` | {_source_cell(row)} | "
                    f"{_cell(row['before'])} | {_cell(row['after'])} |"
                )
            lines.append("")

        return "\n".join(lines), len(new_rows), len(mod_rows)

    def apply_updates(
        self,
        updates_by_id: dict[str, dict[str, str]],
        *,
        replace: bool = False,
    ) -> tuple[str, int]:
        """Return `(new_source, changed_entries)` by splicing only `msgstr` spans."""
        splices: list[tuple[int, int, str]] = []
        changed_entries = 0

        for entry_id, field_map in updates_by_id.items():
            entry = self._by_id.get(entry_id)
            if entry is None:
                continue
            existing = (
                {f"msgstr[{idx}]": val for idx, val in entry.msgstr_plural.items()}
                if entry.is_plural
                else {"msgstr": entry.msgstr}
            )
            entry_changed = False
            for field_name, new_val in field_map.items():
                if field_name not in entry.msgstr_spans:
                    raise ValueError(
                        f"{entry.msgid[:50]!r} ({entry_id}) に翻訳欄 {field_name} は存在しません"
                    )
                old_val = existing.get(field_name, "")
                if old_val and old_val != new_val and not replace:
                    raise ValueError(
                        f"既存訳があります ({entry_id} {entry.msgid[:40]!r}): --replace を指定してください"
                    )
                if old_val == new_val:
                    continue
                start, end = entry.msgstr_spans[field_name]
                # Preserve absence of trailing newline if at very end of file without newline
                raw_slice = self.source[start:end]
                nl = entry.newline if raw_slice.endswith(("\n", "\r\n")) else ""
                replacement = format_msgstr_block(field_name, new_val, nl)
                splices.append((start, end, replacement))
                entry_changed = True
            if entry_changed:
                changed_entries += 1

        if not splices:
            return self.source, 0

        splices.sort(key=lambda item: item[0], reverse=True)
        updated = self.source
        for start, end, replacement in splices:
            updated = updated[:start] + replacement + updated[end:]

        if strip_non_header_msgstr(self.source) != strip_non_header_msgstr(updated):
            raise RuntimeError("Internal safety violation: non-msgstr lines changed")
        return updated, changed_entries


def _parse_metadata(header_msgstr: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    for line in header_msgstr.splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip()] = val.strip()
    return meta


def parse_po(source: str, path: Path | None = None) -> PODocument:
    """Parse PO text into a lossless `PODocument` with character spans for all `msgstr` fields."""
    # Remove UTF-8 BOM if present at start while preserving offsets if none
    if source.startswith("\ufeff"):
        source = source[1:]

    lines = source.splitlines(keepends=True)
    line_offsets: list[int] = []
    pos = 0
    for line in lines:
        line_offsets.append(pos)
        pos += len(line)

    # Group contiguous non-blank lines into blocks
    raw_blocks: list[tuple[int, int]] = []  # (start_line_idx, end_line_idx_exclusive)
    idx = 0
    total_lines = len(lines)
    while idx < total_lines:
        if not lines[idx].strip():
            idx += 1
            continue
        start_idx = idx
        while idx < total_lines and lines[idx].strip():
            idx += 1
        raw_blocks.append((start_idx, idx))

    metadata: dict[str, str] = {}
    entries: list[POEntry] = []
    seen_keys: set[EntryKey] = set()
    obsolete_count = 0
    seen_header = False
    header_span: tuple[int, int] = (0, 0)

    for b_start, b_end in raw_blocks:
        block_start_char = line_offsets[b_start]
        block_end_char = line_offsets[b_end] if b_end < total_lines else len(source)
        flags: list[str] = []
        extracted_comments: list[str] = []
        translator_comments: list[str] = []
        references: list[str] = []
        fields_chunks: dict[str, list[str]] = {}
        field_line_ranges: dict[str, tuple[int, int]] = {}
        current_field: str | None = None
        current_field_start: int | None = None
        is_obsolete = False
        first_content_line = b_start + 1
        newline = "\r\n" if lines[b_start].endswith("\r\n") else "\n"

        for l_idx in range(b_start, b_end):
            raw_line = lines[l_idx]
            stripped = raw_line.strip()
            if stripped.startswith("#~"):
                is_obsolete = True
                break
            if stripped.startswith("#"):
                if current_field is not None and current_field_start is not None:
                    field_line_ranges[current_field] = (current_field_start, l_idx)
                    current_field = None
                    current_field_start = None
                if stripped.startswith("#,"):
                    for fl in stripped[2:].split(","):
                        fl_s = fl.strip()
                        if fl_s:
                            flags.append(fl_s)
                elif stripped.startswith("#."):
                    extracted_comments.append(stripped[2:].strip())
                elif stripped.startswith("#:"):
                    references.append(stripped[2:].strip())
                elif stripped.startswith("#|"):
                    pass
                else:
                    translator_comments.append(stripped[1:].strip())
                continue

            m_kw = KEYWORD_RE.match(raw_line.rstrip("\r\n"))
            if m_kw:
                if current_field is not None and current_field_start is not None:
                    field_line_ranges[current_field] = (current_field_start, l_idx)
                if "msgid" not in fields_chunks and m_kw.group(1) in ("msgctxt", "msgid"):
                    first_content_line = l_idx + 1
                current_field = m_kw.group(1)
                current_field_start = l_idx
                fields_chunks[current_field] = [unescape_po_string(m_kw.group(2))]
                continue

            m_cont = CONTINUATION_RE.match(raw_line.rstrip("\r\n"))
            if m_cont and current_field is not None:
                fields_chunks[current_field].append(unescape_po_string(m_cont.group(1)))
                continue

            raise ValueError(
                f"{path or '<po>'}:{l_idx + 1}: 構文エラー: {raw_line.rstrip()!r}"
            )

        if is_obsolete:
            obsolete_count += 1
            continue

        if current_field is not None and current_field_start is not None:
            field_line_ranges[current_field] = (current_field_start, b_end)

        if "msgid" not in fields_chunks:
            continue

        msgid = "".join(fields_chunks["msgid"])
        msgctxt = "".join(fields_chunks.get("msgctxt", ()))
        msgid_plural = "".join(fields_chunks.get("msgid_plural", ()))

        if msgid == "" and not msgctxt and not seen_header:
            seen_header = True
            header_span = (block_start_char, block_end_char)
            header_msgstr = "".join(fields_chunks.get("msgstr", ()))
            metadata = _parse_metadata(header_msgstr)
            continue

        seen_header = True
        msgstr = ""
        msgstr_plural: dict[int, str] = {}
        msgstr_spans: dict[str, tuple[int, int]] = {}

        for fname, chunks in fields_chunks.items():
            if fname == "msgstr":
                msgstr = "".join(chunks)
                fl_start, fl_end = field_line_ranges[fname]
                end_char = line_offsets[fl_end] if fl_end < total_lines else len(source)
                msgstr_spans[fname] = (line_offsets[fl_start], end_char)
            elif fname.startswith("msgstr["):
                m_pl = PLURAL_FIELD_RE.match(fname)
                if not m_pl:
                    raise ValueError(f"{path or '<po>'}:{first_content_line}: 不正な複数形欄 {fname}")
                p_idx = int(m_pl.group(1))
                msgstr_plural[p_idx] = "".join(chunks)
                fl_start, fl_end = field_line_ranges[fname]
                end_char = line_offsets[fl_end] if fl_end < total_lines else len(source)
                msgstr_spans[fname] = (line_offsets[fl_start], end_char)

        key = (msgctxt, msgid, msgid_plural)
        if key in seen_keys:
            raise ValueError(
                f"{path or '<po>'}:{first_content_line}: 重複する msgid エントリです: {msgid[:50]!r}"
            )
        seen_keys.add(key)

        entries.append(
            POEntry(
                entry_id=compute_entry_id(msgctxt, msgid, msgid_plural),
                linenum=first_content_line,
                msgctxt=msgctxt,
                msgid=msgid,
                msgid_plural=msgid_plural,
                msgstr=msgstr,
                msgstr_plural=msgstr_plural,
                flags=tuple(flags),
                extracted_comments=tuple(extracted_comments),
                translator_comments=tuple(translator_comments),
                references=tuple(references),
                msgstr_spans=msgstr_spans,
                newline=newline,
                block_span=(block_start_char, block_end_char),
            )
        )

    return PODocument(
        source=source,
        metadata=metadata,
        entries=entries,
        obsolete_count=obsolete_count,
        path=path,
        header_span=header_span,
    )


def parse_po_file(path: Path) -> PODocument:
    return parse_po(path.read_text(encoding="utf-8"), path=path)


def validate_with_msgfmt(content: str, directory: Path | None = None) -> str | None:
    """Run `msgfmt -c` on `content` if `msgfmt` is available. Returns error text or None."""
    if shutil.which("msgfmt") is None:
        return None
    fd, tmp_name = tempfile.mkstemp(suffix=".po", dir=directory)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        proc = subprocess.run(
            ["msgfmt", "-c", "-o", os.devnull, str(tmp_path)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return proc.stderr.strip() or "msgfmt failed"
        return None
    finally:
        tmp_path.unlink(missing_ok=True)


def write_po_atomic(path: Path, content: str) -> None:
    """Validate `content` with `msgfmt -c` and atomically replace `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(suffix=".po", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        if path.exists():
            tmp_path.chmod(stat.S_IMODE(path.stat().st_mode))
        if shutil.which("msgfmt") is not None:
            proc = subprocess.run(
                ["msgfmt", "-c", "-o", os.devnull, str(tmp_path)],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                raise ValueError(f"msgfmt 検証エラー: {proc.stderr.strip()}")
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
