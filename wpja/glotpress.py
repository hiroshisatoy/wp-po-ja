"""WordPress.org slug resolution, GlotPress statistics, link builder, PO downloader, and Git helpers."""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from wpja.cst import PODocument, parse_po, strip_non_header_msgstr, write_po_atomic

BASE_URL = "https://translate.wordpress.org"
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
STATS_FIELDS = ("translated", "fuzzy", "untranslated", "waiting", "changesrequested")
PROJECTS = ("stable", "stable-readme", "dev", "dev-readme")
DEFAULT_PROJECTS = ("stable", "stable-readme")
EXPORT_STATUSES = (
    "all",
    "current",
    "untranslated",
    "waiting",
    "changesrequested",
    "fuzzy",
    "warnings",
)
USER_AGENT = "wpja/2.0 (+https://translate.wordpress.org/)"


@dataclass(frozen=True)
class SlugResolution:
    slug: str
    source: str
    inferred: bool


def validate_slug(value: str) -> str:
    if not SLUG_RE.fullmatch(value):
        raise ValueError(f"不正なスラッグ形式です: {value!r}")
    return value


def resolve_slug(value: str) -> SlugResolution:
    """Resolve an explicit slug, WordPress.org/GlotPress URL, or plugin name."""
    candidate = value.strip().strip('`"\'「」').strip()
    if not candidate:
        raise ValueError("プラグインスラッグ、URL、または名前を指定してください")

    if candidate.startswith(("wordpress.org/", "ja.wordpress.org/", "translate.wordpress.org/")):
        candidate = "https://" + candidate
    parsed = urlsplit(candidate)
    if "://" in candidate:
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"未対応の URL です: {candidate}")
        host = parsed.hostname.lower()
        path = parsed.path
        if host == "translate.wordpress.org":
            match = re.search(r"/wp-plugins/([^/]+)(?:/|$)", path)
            source = "translation URL"
        elif host == "wordpress.org" or host.endswith(".wordpress.org"):
            match = re.fullmatch(r"/plugins/([^/]+)/?", path)
            source = "plugin URL"
        else:
            raise ValueError(f"未対応の URL ホストです: {candidate}")
        if not match:
            raise ValueError(f"URL からプラグインスラッグを抽出できません: {candidate}")
        return SlugResolution(validate_slug(unquote(match.group(1))), source, False)

    if SLUG_RE.fullmatch(candidate):
        return SlugResolution(candidate, "explicit slug", False)
    if "/" in candidate:
        raise ValueError(f"スラッグまたは対応 URL ではありません: {candidate}")
    inferred = re.sub(r"[^a-z0-9]+", "-", candidate.lower()).strip("-")
    if not inferred:
        raise ValueError(f"ASCII スラッグを推測できません: {candidate}")
    return SlugResolution(validate_slug(inferred), "plugin name", True)


def build_plugin_links(
    slug: str,
    locale: str = "ja",
    translation_set: str = "default",
) -> dict[str, str]:
    base_proj = f"{BASE_URL}/projects/wp-plugins/{slug}"
    return {
        "plugin_page": f"https://ja.wordpress.org/plugins/{slug}/",
        "glotpress_all": f"{base_proj}/",
        "glotpress_locale": f"{BASE_URL}/locale/{locale}/{translation_set}/wp-plugins/{slug}/",
        "stable": f"{base_proj}/stable/{locale}/{translation_set}/",
        "stable-readme": f"{base_proj}/stable-readme/{locale}/{translation_set}/",
        "dev": f"{base_proj}/dev/{locale}/{translation_set}/",
        "dev-readme": f"{base_proj}/dev-readme/{locale}/{translation_set}/",
    }


class _StatsTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[dict]] = []
        self._row: list[dict] = []
        self._cell: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "tr":
            self._row = []
        elif tag == "td":
            self._cell = {
                "classes": (attr_map.get("class") or "").split(),
                "text": "",
                "links": [],
            }
        elif tag == "a" and self._cell is not None:
            self._cell["links"].append(attr_map.get("href") or "")

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._cell is not None:
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr":
            self.rows.append(self._row)
            self._row = []


def parse_statistics_html(
    html: str,
    slug: str,
    locale: str = "ja",
    translation_set: str = "default",
) -> list[dict]:
    """Extract subproject statistics rows without guessing missing numbers."""
    parser = _StatsTableParser()
    parser.feed(html)
    projects: list[dict] = []
    seen: set[str] = set()
    prefix = f"/projects/wp-plugins/{slug}/"
    suffix = f"/{locale}/{translation_set}/"

    for row in parser.rows:
        names = [c for c in row if "set-name" in c["classes"]]
        if not names:
            continue
        name_cell = names[0]
        links = [
            full
            for raw in name_cell["links"]
            if urlsplit(full := urljoin(BASE_URL, raw)).netloc == "translate.wordpress.org"
            and urlsplit(full).path.startswith(prefix)
            and urlsplit(full).path.endswith(suffix)
        ]
        if not links:
            continue
        path = urlsplit(links[0]).path
        project = path[len(prefix) : -len(suffix)]
        if not project or "/" in project or project in seen:
            raise ValueError(f"予期しないプロジェクト行です: {project!r}")
        seen.add(project)
        text = " ".join(name_cell["text"].split())
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
        counts: dict[str, int | None] = dict.fromkeys(STATS_FIELDS)
        for cell in row:
            if "stats" not in cell["classes"]:
                continue
            for field in STATS_FIELDS:
                if field in cell["classes"]:
                    raw_num = cell["text"].strip()
                    if re.fullmatch(r"\d+(?:,\d{3})*", raw_num):
                        counts[field] = int(raw_num.replace(",", ""))
                    elif raw_num not in ("", "—", "-", "N/A"):
                        raise ValueError(f"不正な統計値 ({field}): {raw_num!r}")
        projects.append(
            {
                "project": project,
                "name": re.sub(r"\s*\d+(?:\.\d+)?\s*%$", "", text),
                "url": links[0],
                "percent": float(pct_match.group(1)) if pct_match else None,
                **counts,
            }
        )
    if not projects:
        raise ValueError("翻訳統計が見つかりません（プラグインが存在しないか未登録です）")
    return projects


def fetch_translation_stats(
    slug: str,
    locale: str = "ja",
    translation_set: str = "default",
    html_file: Path | None = None,
) -> dict:
    slug = validate_slug(slug)
    url = f"{BASE_URL}/locale/{locale}/{translation_set}/wp-plugins/{slug}/"
    if html_file is not None:
        html = html_file.read_text(encoding="utf-8")
    else:
        req = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(req, timeout=30) as resp:
            if getattr(resp, "status", 200) != 200:
                raise ValueError(f"HTTP {resp.status}: {url}")
            html = resp.read().decode("utf-8-sig")
    projects = parse_statistics_html(html, slug, locale, translation_set)
    return {
        "slug": slug,
        "source_url": url,
        "fetched_at": None if html_file else datetime.now(timezone.utc).isoformat(),
        "offline": bool(html_file),
        "projects": projects,
    }


def parse_projects_arg(value: str) -> list[str]:
    items = [p.strip() for p in value.split(",") if p.strip()]
    unknown = [p for p in items if p not in PROJECTS]
    if unknown or not items:
        raise ValueError(f"不正なプロジェクト指定: {value!r} (有効値: {', '.join(PROJECTS)})")
    return items


def po_filename(slug: str, project: str, locale: str = "ja", status: str = "all") -> str:
    if status not in EXPORT_STATUSES:
        raise ValueError(f"不正な status: {status}")
    suffix = f"-{status}" if status != "all" else ""
    return f"wp-plugins-{slug}-{project}-{locale}{suffix}.po"


def export_url(
    slug: str,
    project: str,
    locale: str = "ja",
    translation_set: str = "default",
    status: str = "all",
) -> str:
    if status not in EXPORT_STATUSES:
        raise ValueError(f"不正な status: {status}")
    query = {"format": "po"}
    if status == "warnings":
        query["filters[warnings]"] = "yes"
    elif status != "all":
        query["filters[status]"] = status
    return (
        f"{BASE_URL}/projects/wp-plugins/{quote(slug)}/{quote(project)}/"
        f"{quote(locale)}/{quote(translation_set)}/export-translations?{urlencode(query)}"
    )


def git_repo_root(start: Path) -> Path | None:
    target = start if start.is_dir() else start.parent
    res = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return Path(res.stdout.strip()).resolve()


def can_replace_tracked(path: Path) -> bool:
    tracked = subprocess.run(
        ["git", "-C", str(path.parent), "ls-files", "--error-unmatch", "--", path.name],
        capture_output=True,
    )
    if tracked.returncode != 0:
        return False
    st = subprocess.run(
        ["git", "-C", str(path.parent), "status", "--porcelain", "--", path.name],
        capture_output=True,
        text=True,
    )
    return st.returncode == 0 and not st.stdout.strip()


def git_base_source(path: Path, base: str = "HEAD") -> str | None:
    repo = git_repo_root(path)
    if repo is None:
        return None
    rel = path.resolve().relative_to(repo).as_posix()
    res = subprocess.run(
        ["git", "-C", str(repo), "show", f"{base}:{rel}"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def verify_source_preservation(path: Path, base: str = "HEAD") -> str | None:
    """Verify against Git `base` that header and all non-msgstr lines are untouched."""
    prev = git_base_source(path, base)
    if prev is None:
        return f"Git 比較元 ({base}) から {path.name} を取得できません"
    curr = path.read_text(encoding="utf-8")
    if strip_non_header_msgstr(prev) != strip_non_header_msgstr(curr):
        return "ヘッダーまたは msgstr 以外の行（msgid / コメント等）が比較元から変更されています"
    return None


def commit_only_files(paths: list[Path], message: str) -> str | None:
    """Stage and commit ONLY `paths` (`git commit --only`), returning new short commit SHA."""
    if not paths:
        return None
    repo = git_repo_root(paths[0])
    if repo is None:
        raise ValueError("Git リポジトリ外のためコミットできません (--no-commit を使用)")
    rels = [path.resolve().relative_to(repo).as_posix() for path in paths]
    # Check if any of `rels` actually differ from HEAD/index
    st = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--", *rels],
        capture_output=True,
        text=True,
        check=True,
    )
    if not st.stdout.strip():
        return None
    subprocess.run(["git", "-C", str(repo), "add", "--", *rels], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--only", "-m", message, "--", *rels],
        check=True,
        capture_output=True,
        text=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return sha


def git_previous_commit_for_file(path: Path) -> str | None:
    """Return the short SHA of the commit immediately before the latest commit touching `path`."""
    repo = git_repo_root(path)
    if repo is None:
        return None
    rel = path.resolve().relative_to(repo).as_posix()
    proc = subprocess.run(
        ["git", "-C", str(repo), "log", "-n", "2", "--format=%h", "--", rel],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    shas = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return shas[1] if len(shas) >= 2 else None


def download_plugin_pos(
    slug: str,
    projects: Iterable[str],
    output_dir: Path,
    *,
    locale: str = "ja",
    translation_set: str = "default",
    status: str = "all",
    delay: float = 0.5,
    overwrite: bool = False,
) -> list[tuple[Path, str, PODocument]]:
    """Download and validate PO files, returning `[(path, 'updated'|'unchanged', doc), ...]`."""
    slug = validate_slug(slug)
    output_dir.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[Path, bool, str, PODocument]] = []

    for idx, proj in enumerate(projects):
        if idx > 0 and delay > 0:
            time.sleep(delay)
        url = export_url(slug, proj, locale, translation_set, status)
        req = Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(req, timeout=60) as resp:
                code = getattr(resp, "status", 200)
                ctype = resp.headers.get("Content-Type", "")
                raw = resp.read()
        except HTTPError as err:
            raise RuntimeError(f"HTTP {err.code}: {url}") from err
        except URLError as err:
            raise RuntimeError(f"通信エラー ({url}): {err}") from err

        if code != 200:
            raise RuntimeError(f"HTTP {code}: {url}")
        head_lower = raw[:2048].lstrip().lower()
        if (
            "text/html" in ctype.lower()
            or b"<html" in head_lower
            or b"<!doctype html" in head_lower
            or b"msgid" not in raw
        ):
            raise RuntimeError(f"PO ファイルではないレスポンスです: {url}")

        text = raw.decode("utf-8-sig")
        dest = output_dir / po_filename(slug, proj, locale, status)
        doc = parse_po(text, path=dest)
        if status == "untranslated" and any(e.primary_msgstr for e in doc.entries):
            raise RuntimeError("untranslated フィルター出力に翻訳済みエントリが含まれています")

        if dest.exists():
            if dest.read_text(encoding="utf-8") == text:
                staged.append((dest, False, text, doc))
                continue
            if not (overwrite or can_replace_tracked(dest)):
                raise RuntimeError(
                    f"未コミットのローカル変更があるため上書きを中止しました: {dest} (--overwrite で強制上書き)"
                )
        staged.append((dest, True, text, doc))

    results: list[tuple[Path, str, PODocument]] = []
    for dest, should_write, text, doc in staged:
        if should_write:
            write_po_atomic(dest, text)
            results.append((dest, "updated", doc))
        else:
            results.append((dest, "unchanged", doc))
    return results
