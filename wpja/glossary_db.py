"""Zero-dependency SQLite store for WordPress.org Locale & Project Glossaries.

Stores both:
- Locale glossaries (e.g. `ja/default` official WordPress.org Japanese glossary)
- Project glossaries (e.g. `wp-plugins/ai` stable/dev, `wp-plugins/woocommerce` dev,
  `meta/playground`)

Automatically seeds the locale glossary from the bundled CSV on first access so
offline/zero-config workflows work immediately, while allowing instant indexed
lookups and live GlotPress sync via `wpja glossary --sync [--slug <slug>]`.
"""

from __future__ import annotations

import csv
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE_URL = "https://translate.wordpress.org"
USER_AGENT = "wpja/2.0 (+https://translate.wordpress.org/)"
BUNDLED_GLOSSARY_CSV = Path(__file__).resolve().parent / "data" / "wporg-ja-glossary.csv"

PO_PLUGIN_SLUG_RE = re.compile(
    r"^wp-plugins-([a-z0-9-]+?)-(?:stable|dev)(?:-readme)?-(?:all-|waiting-|untranslated-)?[a-z]{2,3}(?:_[A-Z]{2})?(?:-[a-z]+)?\.po$"
)
PO_META_SLUG_RE = re.compile(
    r"^meta-([a-z0-9-]+?)-[a-z]{2,3}(?:_[A-Z]{2})?(?:-[a-z]+)?\.po$"
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS glossary_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    locale TEXT NOT NULL,
    translation_set TEXT NOT NULL,
    slug TEXT NOT NULL,
    subproject TEXT NOT NULL,
    source_url TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL,
    entry_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(scope, locale, translation_set, slug, subproject)
);

CREATE TABLE IF NOT EXISTS glossary_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES glossary_sources(id) ON DELETE CASCADE,
    en TEXT NOT NULL,
    en_lower TEXT NOT NULL,
    ja TEXT NOT NULL,
    pos TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_glossary_entries_source_en
    ON glossary_entries(source_id, en_lower);

CREATE INDEX IF NOT EXISTS idx_glossary_entries_en
    ON glossary_entries(en_lower);
"""


def resolve_glossary_db_path(db_path: Path | None = None) -> Path:
    """Resolve the active SQLite glossary DB path (arg > WPJA_GLOSSARY_DB > ~/.cache/wpja/glossary.sqlite3)."""
    if db_path is not None:
        return db_path
    env_path = os.environ.get("WPJA_GLOSSARY_DB", "").strip()
    if env_path:
        return Path(env_path)
    return Path.home() / ".cache" / "wpja" / "glossary.sqlite3"


def infer_project_slug_from_filename(file_name: str) -> str:
    """Infer plugin slug or meta project path from a standard WordPress PO filename."""
    name = Path(file_name).name
    m = PO_PLUGIN_SLUG_RE.match(name)
    if m:
        return m.group(1)
    m_meta = PO_META_SLUG_RE.match(name)
    if m_meta:
        return f"meta/{m_meta.group(1)}"
    return ""


def locale_glossary_export_url(locale: str = "ja", translation_set: str = "default") -> str:
    return f"{BASE_URL}/locale/{locale}/{translation_set}/glossary/-export/"


def project_glossary_export_url(
    slug: str,
    *,
    subproject: str = "stable",
    locale: str = "ja",
    translation_set: str = "default",
) -> str:
    """Build GlotPress project glossary CSV export URL for a plugin slug or project path."""
    if "/" in slug:
        # Explicit GlotPress project path (e.g. 'meta/playground' or 'wp-themes/twentytwentyfive')
        path = slug.strip("/")
        if subproject:
            return f"{BASE_URL}/projects/{path}/{subproject}/{locale}/{translation_set}/glossary/-export/"
        return f"{BASE_URL}/projects/{path}/{locale}/{translation_set}/glossary/-export/"
    return f"{BASE_URL}/projects/wp-plugins/{slug}/{subproject}/{locale}/{translation_set}/glossary/-export/"


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path) -> None:
    with _connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)


def parse_glossary_csv_text(raw: str) -> list[dict[str, str]]:
    """Parse GlotPress glossary CSV text into normalized row dicts."""
    reader = csv.DictReader(raw.splitlines())
    if not reader.fieldnames or "en" not in reader.fieldnames or "ja" not in reader.fieldnames:
        raise ValueError("不正な用語集 CSV 形式です (en, ja 列が必要)")
    rows: list[dict[str, str]] = []
    for row in reader:
        en = (row.get("en") or "").strip()
        ja = (row.get("ja") or "").strip()
        pos = (row.get("pos") or "").strip()
        desc = (row.get("description") or "").strip()
        if not en:
            continue
        rows.append({"en": en, "ja": ja, "pos": pos, "description": desc})
    return rows


def upsert_glossary_rows(
    db_path: Path,
    *,
    scope: str,
    locale: str,
    translation_set: str,
    slug: str,
    subproject: str,
    source_url: str,
    rows: list[dict[str, str]],
) -> int:
    """Atomically replace entries for a glossary source in SQLite."""
    init_db(db_path)
    now = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        existing = conn.execute(
            """
            SELECT id FROM glossary_sources
            WHERE scope = ? AND locale = ? AND translation_set = ? AND slug = ? AND subproject = ?
            """,
            (scope, locale, translation_set, slug, subproject),
        ).fetchone()
        if existing:
            source_id = int(existing["id"])
            conn.execute("DELETE FROM glossary_entries WHERE source_id = ?", (source_id,))
            conn.execute(
                """
                UPDATE glossary_sources
                SET source_url = ?, synced_at = ?, entry_count = ?
                WHERE id = ?
                """,
                (source_url, now, len(rows), source_id),
            )
        else:
            cur = conn.execute(
                """
                INSERT INTO glossary_sources
                    (scope, locale, translation_set, slug, subproject, source_url, synced_at, entry_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (scope, locale, translation_set, slug, subproject, source_url, now, len(rows)),
            )
            source_id = int(cur.lastrowid)

        if rows:
            conn.executemany(
                """
                INSERT INTO glossary_entries (source_id, en, en_lower, ja, pos, description)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        source_id,
                        r["en"],
                        r["en"].lower(),
                        r["ja"],
                        r.get("pos", ""),
                        r.get("description", ""),
                    )
                    for r in rows
                ],
            )
    return len(rows)


def ensure_db_seeded(
    db_path: Path | None = None,
    *,
    bundled_csv: Path | None = None,
    locale: str = "ja",
    translation_set: str = "default",
) -> Path:
    """Ensure SQLite DB exists and has the locale glossary seeded from the bundled CSV."""
    resolved = resolve_glossary_db_path(db_path)
    init_db(resolved)
    with _connect(resolved) as conn:
        row = conn.execute(
            """
            SELECT id FROM glossary_sources
            WHERE scope = 'locale' AND locale = ? AND translation_set = ? AND slug = '' AND subproject = ''
            """,
            (locale, translation_set),
        ).fetchone()
    if row is not None:
        return resolved

    csv_file = bundled_csv or BUNDLED_GLOSSARY_CSV
    if csv_file.is_file():
        rows = parse_glossary_csv_text(csv_file.read_text(encoding="utf-8-sig"))
        upsert_glossary_rows(
            resolved,
            scope="locale",
            locale=locale,
            translation_set=translation_set,
            slug="",
            subproject="",
            source_url=f"bundled:{csv_file.name}",
            rows=rows,
        )
    return resolved


def _fetch_csv_text(url: str) -> str | None:
    """Fetch CSV text from GlotPress; returns None on HTTP 404 (glossary not defined)."""
    req = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(req, timeout=25) as resp:
            if getattr(resp, "status", 200) != 200:
                raise ValueError(f"HTTP {resp.status}: {url}")
            return resp.read().decode("utf-8-sig")
    except HTTPError as err:
        if err.code == 404:
            return None
        raise ValueError(f"HTTP {err.code}: {url}") from err


def sync_locale_glossary_db(
    db_path: Path | None = None,
    *,
    locale: str = "ja",
    translation_set: str = "default",
    also_write_csv: Path | None = None,
) -> dict:
    """Download the official WordPress.org locale glossary CSV and store it in SQLite."""
    resolved = resolve_glossary_db_path(db_path)
    url = locale_glossary_export_url(locale, translation_set)
    raw = _fetch_csv_text(url)
    if raw is None:
        raise ValueError(f"Locale glossary が見つかりません (404): {url}")
    rows = parse_glossary_csv_text(raw)
    count = upsert_glossary_rows(
        resolved,
        scope="locale",
        locale=locale,
        translation_set=translation_set,
        slug="",
        subproject="",
        source_url=url,
        rows=rows,
    )
    if also_write_csv is not None:
        also_write_csv.parent.mkdir(parents=True, exist_ok=True)
        also_write_csv.write_text(raw, encoding="utf-8")
    return {
        "scope": "locale",
        "locale": locale,
        "translation_set": translation_set,
        "url": url,
        "rows": count,
        "db_path": str(resolved),
    }


def sync_project_glossary_db(
    slug: str,
    db_path: Path | None = None,
    *,
    locale: str = "ja",
    translation_set: str = "default",
    subprojects: tuple[str, ...] | None = None,
) -> dict:
    """Download project glossary CSV(s) from GlotPress and store them in SQLite.

    For plugin slugs (no '/'), probes `stable` and `dev` by default because some plugins
    define their project glossary on `stable`, some on `dev`, and some on both.
    """
    resolved = ensure_db_seeded(db_path, locale=locale, translation_set=translation_set)
    clean_slug = slug.strip().strip("/")
    if not clean_slug:
        raise ValueError("プロジェクトスラッグを指定してください")

    if subprojects is not None:
        targets = subprojects
    elif "/" in clean_slug:
        targets = ("",)
    else:
        targets = ("stable", "dev")

    synced: list[dict] = []
    total_rows = 0
    for sub in targets:
        url = project_glossary_export_url(
            clean_slug, subproject=sub, locale=locale, translation_set=translation_set
        )
        raw = _fetch_csv_text(url)
        if raw is None:
            synced.append({"subproject": sub or "(root)", "url": url, "status": "not_found", "rows": 0})
            continue
        rows = parse_glossary_csv_text(raw)
        count = upsert_glossary_rows(
            resolved,
            scope="project",
            locale=locale,
            translation_set=translation_set,
            slug=clean_slug,
            subproject=sub,
            source_url=url,
            rows=rows,
        )
        total_rows += count
        synced.append({"subproject": sub or "(root)", "url": url, "status": "synced", "rows": count})

    return {
        "scope": "project",
        "slug": clean_slug,
        "locale": locale,
        "translation_set": translation_set,
        "total_rows": total_rows,
        "subprojects": synced,
        "db_path": str(resolved),
    }


def load_entries_from_db(
    db_path: Path | None = None,
    *,
    scope: str,
    slug: str = "",
    locale: str = "ja",
    translation_set: str = "default",
) -> list[dict[str, str]]:
    """Load glossary rows from SQLite for a given scope ('locale' or 'project') and slug."""
    resolved = ensure_db_seeded(db_path, locale=locale, translation_set=translation_set)
    with _connect(resolved) as conn:
        if scope == "locale":
            rows = conn.execute(
                """
                SELECT e.en, e.ja, e.pos, e.description, s.scope, s.slug, s.subproject
                FROM glossary_entries e
                JOIN glossary_sources s ON s.id = e.source_id
                WHERE s.scope = 'locale' AND s.locale = ? AND s.translation_set = ?
                ORDER BY e.id
                """,
                (locale, translation_set),
            ).fetchall()
        else:
            # Order `stable` after `dev` so when merging into a dict, `stable` wins on exact collision
            rows = conn.execute(
                """
                SELECT e.en, e.ja, e.pos, e.description, s.scope, s.slug, s.subproject
                FROM glossary_entries e
                JOIN glossary_sources s ON s.id = e.source_id
                WHERE s.scope = 'project' AND s.slug = ? AND s.locale = ? AND s.translation_set = ?
                ORDER BY CASE s.subproject WHEN 'dev' THEN 0 WHEN 'stable' THEN 1 ELSE 2 END, e.id
                """,
                (slug, locale, translation_set),
            ).fetchall()
    return [dict(r) for r in rows]


def list_glossary_sources(db_path: Path | None = None) -> list[dict]:
    """List all locale and project glossary sources stored in SQLite."""
    resolved = ensure_db_seeded(db_path)
    with _connect(resolved) as conn:
        rows = conn.execute(
            """
            SELECT scope, locale, translation_set, slug, subproject, source_url, synced_at, entry_count
            FROM glossary_sources
            ORDER BY CASE scope WHEN 'locale' THEN 0 ELSE 1 END, slug, subproject
            """
        ).fetchall()
    return [dict(r) for r in rows]


def search_glossary_db(
    query: str,
    *,
    slug: str = "",
    db_path: Path | None = None,
    locale: str = "ja",
    translation_set: str = "default",
) -> list[dict]:
    """Fast SQLite LIKE search across locale and (optionally) project glossaries."""
    resolved = ensure_db_seeded(db_path, locale=locale, translation_set=translation_set)
    like = f"%{query.strip().lower()}%"
    with _connect(resolved) as conn:
        if slug:
            rows = conn.execute(
                """
                SELECT e.en, e.ja, e.pos, e.description, s.scope, s.slug, s.subproject
                FROM glossary_entries e
                JOIN glossary_sources s ON s.id = e.source_id
                WHERE s.locale = ? AND s.translation_set = ?
                  AND ((s.scope = 'locale') OR (s.scope = 'project' AND s.slug = ?))
                  AND (e.en_lower LIKE ? OR LOWER(e.ja) LIKE ?)
                ORDER BY CASE s.scope WHEN 'project' THEN 0 ELSE 1 END, e.en_lower
                LIMIT 60
                """,
                (locale, translation_set, slug, like, like),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT e.en, e.ja, e.pos, e.description, s.scope, s.slug, s.subproject
                FROM glossary_entries e
                JOIN glossary_sources s ON s.id = e.source_id
                WHERE s.locale = ? AND s.translation_set = ?
                  AND (e.en_lower LIKE ? OR LOWER(e.ja) LIKE ?)
                ORDER BY CASE s.scope WHEN 'project' THEN 0 ELSE 1 END, s.slug, e.en_lower
                LIMIT 60
                """,
                (locale, translation_set, like, like),
            ).fetchall()
    return [dict(r) for r in rows]
