"""Unified CLI (`wpja`) for WordPress Japanese PO translation and auditing.

Subcommands:
- `inspect`: Resolve slug, fetch live WordPress.org stats, check local POs, print links.
- `sync`: Download selected GlotPress PO projects, validate, and commit baseline POs.
- `batch`: Emit deduplicated work packets with short IDs, dynamic glossary, and TM hits.
- `apply`: Apply translations by short ID across all target POs with write-time lint gate.
- `audit`: Run 3-tier structural, style-guide, glossary, and cross-file drift checks.
- `review`: Extract aspect-sliced views (`ui`, `changelog`, `faq`, `long`, `terms`) for multi-pass review.
- `finish`: Verify `msgfmt`, header/`msgid` invariance, completion, commit POs, and print report links.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from wpja.cst import (
    EntryKey,
    PODocument,
    POEntry,
    compute_entry_id,
    parse_po,
    parse_po_file,
    validate_with_msgfmt,
    write_po_atomic,
)
from wpja.glossary import (
    get_merged_glossary,
    glossary_stats,
    match_glossary_for_source,
    sync_official_glossary,
    sync_project_glossary,
)
from wpja.glossary_db import (
    infer_project_slug_from_filename,
    resolve_glossary_db_path,
    search_glossary_db,
)
from wpja.glotpress import (
    DEFAULT_PROJECTS,
    EXPORT_STATUSES,
    STATS_FIELDS,
    build_plugin_links,
    commit_only_files,
    download_plugin_pos,
    fetch_translation_stats,
    git_base_source,
    git_previous_commit_for_file,
    parse_projects_arg,
    po_filename,
    resolve_slug,
    validate_slug,
    verify_source_preservation,
)
from wpja.linter import (
    SEVERITY_RANK,
    Diagnostic,
    lint_documents,
    lint_entry,
    normalize_translation,
)
from wpja.review import build_aspect_slice
from wpja.tm import build_tm


def _add_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("paths", nargs="*", help="対象 PO ファイルパス")
    parser.add_argument("--slug", help="プラグインスラッグ")
    parser.add_argument(
        "-p",
        "--projects",
        default=",".join(DEFAULT_PROJECTS),
        help="対象プロジェクト (既定: stable,stable-readme)",
    )
    parser.add_argument("--po-dir", type=Path, default=Path("po"), help="PO ディレクトリ (既定: po)")
    parser.add_argument("--locale", default="ja", help="ロケール (既定: ja)")


def _resolve_target_paths(args: argparse.Namespace) -> list[Path]:
    if getattr(args, "paths", None):
        paths = [Path(p) for p in args.paths]
        for p in paths:
            if not p.is_file():
                raise ValueError(f"PO ファイルが見つかりません: {p}")
        return paths
    if getattr(args, "slug", None):
        slug = validate_slug(args.slug)
        projects = parse_projects_arg(args.projects)
        found = [
            path
            for proj in projects
            if (path := args.po_dir / po_filename(slug, proj, args.locale)).is_file()
        ]
        if not found:
            raise ValueError(
                f"{args.po_dir} に {slug} ({','.join(projects)}) の PO が見つかりません。先に `wpja sync` を実行してください"
            )
        return found
    raise ValueError("対象 PO ファイルパスまたは `--slug` を指定してください")


def _load_target_docs(paths: list[Path]) -> list[tuple[Path, PODocument]]:
    return [(p, parse_po_file(p)) for p in paths]


def _summarize_doc(path: Path, doc: PODocument) -> dict:
    nplurals = doc.nplurals
    total = len(doc.entries)
    translated = sum(e.is_translated(nplurals) for e in doc.entries)
    fuzzy = sum(e.is_fuzzy for e in doc.entries)
    pending = total - translated
    high_pending = sum(
        e.priority == "high" and not e.is_translated(nplurals) for e in doc.entries
    )
    return {
        "file": str(path),
        "total": total,
        "translated": translated,
        "pending": pending,
        "fuzzy": fuzzy,
        "high_pending": high_pending,
        "percent": round(100.0 * translated / total, 1) if total else 100.0,
    }


def _git_changed_keys(docs: list[tuple[Path, PODocument]], base: str) -> dict[str, set[EntryKey]]:
    changed: dict[str, set[EntryKey]] = {}
    for path, doc in docs:
        prev_src = git_base_source(path, base)
        if prev_src is None:
            changed[str(path)] = {e.key for e in doc.entries}
            continue
        base_doc = parse_po(prev_src, path=path)
        base_state = {
            e.key: (e.msgstr, dict(e.msgstr_plural), e.is_fuzzy)
            for e in base_doc.entries
        }
        diff_keys = {
            e.key
            for e in doc.entries
            if base_state.get(e.key) != (e.msgstr, dict(e.msgstr_plural), e.is_fuzzy)
        }
        changed[str(path)] = diff_keys
    return changed


# ---------------------------------------------------------------------------
# Subcommand 1: inspect
# ---------------------------------------------------------------------------
def cmd_inspect(args: argparse.Namespace) -> int:
    res = resolve_slug(args.plugin)
    links = build_plugin_links(res.slug, args.locale, args.translation_set)

    stats_data = None
    stats_error = None
    if not args.offline or args.html_file:
        try:
            stats_data = fetch_translation_stats(
                res.slug, args.locale, args.translation_set, html_file=args.html_file
            )
        except Exception as err:  # noqa: BLE001
            stats_error = str(err)

    local_pos = []
    if args.po_dir.is_dir():
        for proj in ("stable", "stable-readme", "dev", "dev-readme"):
            candidate = args.po_dir / po_filename(res.slug, proj, args.locale)
            if candidate.is_file():
                local_pos.append(_summarize_doc(candidate, parse_po_file(candidate)))

    payload = {
        "slug": res.slug,
        "source": res.source,
        "inferred": res.inferred,
        "links": links,
        "remote_stats": stats_data,
        "remote_stats_error": stats_error,
        "local_pos": local_pos,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    inferred_note = " (プラグイン名からの推測 — 実在を確認してください)" if res.inferred else ""
    print(f"Slug: {res.slug} [{res.source}]{inferred_note}")
    print(f"翻訳状況ページ: {links['glotpress_locale']}")
    print(f"プラグインページ: {links['plugin_page']}")

    if stats_data:
        print(f"\n### WordPress.org 最新翻訳状況 (取得: {stats_data['fetched_at'] or 'offline'})")
        print("| Project | Translated % | Translated | Fuzzy | Untranslated | Waiting | Changes requested |")
        print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for proj in stats_data["projects"]:
            nums = [proj["percent"]] + [proj[f] for f in STATS_FIELDS]
            cells = ["取得不可" if n is None else f"{n:g}" for n in nums]
            print(f"| [{proj['name']}]({proj['url']}) (`{proj['project']}`) | " + " | ".join(cells) + " |")
    elif stats_error:
        print(f"\n[注意] WordPress.org 翻訳統計を取得できませんでした: {stats_error}")

    if local_pos:
        print("\n### ローカル PO 状態")
        for row in local_pos:
            print(
                f"- {row['file']}: {row['translated']}/{row['total']} ({row['percent']}%) "
                f"| 未完了 {row['pending']} | fuzzy {row['fuzzy']} | 高優先度未完了 {row['high_pending']}"
            )
    else:
        print("\n### ローカル PO 状態\n- ローカルに取得済みの PO はありません")
    return 0


# ---------------------------------------------------------------------------
# Subcommand 2: sync
# ---------------------------------------------------------------------------
def cmd_sync(args: argparse.Namespace) -> int:
    slug = validate_slug(args.slug)
    projects = parse_projects_arg(args.projects)
    results = download_plugin_pos(
        slug,
        projects,
        args.po_dir,
        locale=args.locale,
        translation_set=args.translation_set,
        status=args.status,
        delay=args.delay,
        overwrite=args.overwrite,
    )
    updated_paths = [path for path, state, _ in results if state == "updated"]
    commit_sha = None
    if updated_paths and not args.no_commit:
        commit_sha = commit_only_files(updated_paths, f"{slug} の PO を取得")

    # Best-effort sync of the plugin's GlotPress Project Glossary into SQLite
    project_glossary_info: dict | None = None
    if not getattr(args, "no_glossary", False):
        try:
            project_glossary_info = sync_project_glossary(
                slug,
                locale=args.locale,
                translation_set=args.translation_set,
            )
        except Exception:
            project_glossary_info = None

    rows = [
        {"state": state, **_summarize_doc(path, doc)}
        for path, state, doc in results
    ]
    if args.json:
        print(
            json.dumps(
                {
                    "slug": slug,
                    "commit": commit_sha,
                    "files": rows,
                    "project_glossary": project_glossary_info,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    for row in rows:
        print(
            f"[{row['state']}] {row['file']}: {row['translated']}/{row['total']} "
            f"({row['percent']}%) | 未完了 {row['pending']}"
        )
    if project_glossary_info and project_glossary_info.get("total_rows", 0) > 0:
        subs = ", ".join(
            f"{s['subproject']}={s['rows']}"
            for s in project_glossary_info.get("subprojects", [])
            if s.get("rows", 0) > 0
        )
        print(f"プロジェクト用語集を SQLite へ同期: {slug} ({subs})")
    if commit_sha:
        print(f"コミット完了: {commit_sha} ({slug} の PO を取得)")
    return 0


# ---------------------------------------------------------------------------
# Subcommand 3: batch
# ---------------------------------------------------------------------------
def cmd_batch(args: argparse.Namespace) -> int:
    paths = _resolve_target_paths(args)
    docs = _load_target_docs(paths)
    tm_dirs = [Path(d) for d in args.tm_dir] if args.tm_dir else []
    tm = build_tm(docs, po_dir=args.po_dir, extra_tm_dirs=tm_dirs)

    # Precompute diagnostics if mode includes flagged items
    diags_by_id: dict[str, list[Diagnostic]] = {}
    if args.mode in ("todo", "flagged"):
        for diag in lint_documents(docs, check_untranslated=False):
            if SEVERITY_RANK[diag.severity] <= SEVERITY_RANK[args.min_severity]:
                diags_by_id.setdefault(diag.entry_id, []).append(diag)

    # Deduplicate across target PO files (prefer `stable` before `readme` in file order)
    ordered_docs = sorted(
        docs, key=lambda pair: (0 if "-stable-ja.po" in pair[0].name else 1, pair[0].name)
    )
    grouped: dict[str, dict] = {}
    for path, doc in ordered_docs:
        nplurals = doc.nplurals
        for entry in doc.entries:
            is_untrans = not entry.is_translated(nplurals)
            entry_diags = diags_by_id.get(entry.entry_id, [])
            include = (
                (args.mode == "untranslated" and is_untrans)
                or (args.mode == "flagged" and bool(entry_diags))
                or (args.mode == "todo" and (is_untrans or bool(entry_diags)))
                or (args.mode == "all")
            )
            if not include:
                continue

            if entry.entry_id in grouped:
                grouped[entry.entry_id]["targets"].append(f"{path.name}:{entry.linenum}")
                if not grouped[entry.entry_id].get("current_msgstr") and entry.primary_msgstr:
                    grouped[entry.entry_id]["current_msgstr"] = entry.primary_msgstr
                continue

            item: dict = {
                "id": entry.entry_id,
                "status": "untranslated" if is_untrans else "flagged" if entry_diags else "translated",
                "priority": entry.priority,
                "targets": [f"{path.name}:{entry.linenum}"],
            }
            if entry.msgctxt:
                item["msgctxt"] = entry.msgctxt
            item["msgid"] = entry.msgid
            if entry.is_plural:
                item["msgid_plural"] = entry.msgid_plural
                item["msgstr_plural"] = {
                    str(i): entry.msgstr_plural.get(i, "") for i in range(nplurals)
                }
            else:
                item["msgstr"] = entry.msgstr

            comments = [*entry.extracted_comments, *entry.translator_comments]
            if comments:
                item["comment"] = " | ".join(comments)
            if entry.references:
                item["refs"] = list(entry.references[:3])

            batch_slug = args.slug or infer_project_slug_from_filename(path.name)
            glossary_hits = match_glossary_for_source(
                entry.msgid,
                entry.msgid_plural,
                slug=batch_slug,
            )
            if glossary_hits:
                item["glossary"] = glossary_hits

            exact_hits = tm.lookup_exact(entry.key)
            if exact_hits:
                item["tm_exact"] = [
                    {"msgstr": m.msgstr, "source": m.source} for m in exact_hits
                ]
            elif is_untrans:
                sim_hits = tm.lookup_similar(entry.msgid)
                if sim_hits:
                    item["tm_similar"] = [
                        {"msgid": m.msgid, "msgstr": m.msgstr, "score": m.score}
                        for m in sim_hits
                    ]

            if entry_diags:
                item["issues"] = [
                    f"[{d.severity}] {d.rule}: {d.message}"
                    + (f" ({d.suggestion})" if d.suggestion else "")
                    for d in entry_diags
                ]
            grouped[entry.entry_id] = item

    # Sort: untranslated high-priority -> flagged errors -> untranslated normal -> others
    def _sort_key(rec: dict) -> tuple[int, int, str]:
        prio_rank = 0 if rec["priority"] == "high" else 2 if rec["priority"] == "low" else 1
        st_rank = 0 if rec["status"] == "untranslated" else 1
        return (prio_rank, st_rank, rec["targets"][0])

    items = sorted(grouped.values(), key=_sort_key)
    total = len(items)
    if args.limit > 0:
        items = items[: args.limit]

    if args.format == "map":
        out_obj: object = {
            rec["id"]: (
                rec["msgstr_plural"]
                if "msgstr_plural" in rec
                else (rec.get("tm_exact", [{}])[0].get("msgstr", "") if args.prefill_exact and not rec["msgstr"] else rec["msgstr"])
            )
            for rec in items
        }
    else:
        if args.prefill_exact:
            for rec in items:
                if rec["status"] == "untranslated" and rec.get("tm_exact"):
                    best = rec["tm_exact"][0]["msgstr"]
                    if "msgstr_plural" in rec:
                        rec["msgstr_plural"]["0"] = best
                    else:
                        rec["msgstr"] = best
                    rec["prefilled"] = True
        out_obj = {
            "total_matching": total,
            "count": len(items),
            "files": [str(p) for p in paths],
            "entries": items,
        }

    rendered = json.dumps(out_obj, ensure_ascii=False, indent=2) + "\n"
    if args.output and args.output != "-":
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        print(f"ワークパケット出力完了: {out_path} ({len(items)}/{total} 件, 重複統合済み)")
    else:
        sys.stdout.write(rendered)
    return 0


# ---------------------------------------------------------------------------
# Subcommand 4: apply
# ---------------------------------------------------------------------------
def _parse_apply_payload(raw_text: str) -> dict[str, dict[str, str]]:
    """Parse either `{id: msgstr}`, `{"entries": [...]}`, or `[{id|msgid, msgstr}, ...]`."""
    data = json.loads(raw_text)
    if isinstance(data, dict) and "entries" in data and isinstance(data["entries"], list):
        data = data["entries"]

    updates: dict[str, dict[str, str]] = {}
    if isinstance(data, dict):
        for entry_id, val in data.items():
            if not isinstance(entry_id, str) or not entry_id:
                raise ValueError(f"不正な ID キーです: {entry_id!r}")
            if isinstance(val, str):
                if not val:
                    continue
                updates[entry_id] = {"msgstr": val}
            elif isinstance(val, dict):
                if any(not isinstance(v, str) or not v for v in val.values()):
                    continue
                updates[entry_id] = {
                    (k if k.startswith("msgstr") else f"msgstr[{k}]"): v
                    for k, v in val.items()
                }
            else:
                raise ValueError(f"ID {entry_id!r} の翻訳値が不正です")
        return updates

    if isinstance(data, list):
        for idx, item in enumerate(data, 1):
            if not isinstance(item, dict):
                raise ValueError(f"項目 {idx}: オブジェクトである必要があります")
            entry_id = item.get("id")
            if not entry_id:
                msgid = item.get("msgid")
                if not isinstance(msgid, str) or not msgid:
                    raise ValueError(f"項目 {idx}: `id` または `msgid` が必要です")
                entry_id = compute_entry_id(
                    item.get("msgctxt", ""),
                    msgid,
                    item.get("msgid_plural", ""),
                )
            if "msgstr_plural" in item and item["msgstr_plural"]:
                pl = item["msgstr_plural"]
                if not isinstance(pl, dict):
                    raise ValueError(f"項目 {idx}: `msgstr_plural` はオブジェクトにしてください")
                if all(isinstance(v, str) and v for v in pl.values()):
                    updates[entry_id] = {
                        (k if k.startswith("msgstr") else f"msgstr[{k}]"): v
                        for k, v in pl.items()
                    }
            elif isinstance(item.get("msgstr"), str) and item["msgstr"]:
                updates[entry_id] = {"msgstr": item["msgstr"]}
        return updates

    raise ValueError("翻訳 JSON は `{id: msgstr}` マップまたは配列形式で指定してください")


def cmd_apply(args: argparse.Namespace) -> int:
    paths = _resolve_target_paths(args)
    docs = _load_target_docs(paths)
    raw = sys.stdin.read() if args.translations == "-" else Path(args.translations).read_text(encoding="utf-8")
    updates = _parse_apply_payload(raw)
    if not updates:
        raise ValueError("適用可能な非空の翻訳エントリが JSON 内にありません")

    # Verify all IDs exist in at least one target PO (unless --ignore-missing)
    known_ids: dict[str, POEntry] = {}
    for _, doc in docs:
        for entry in doc.entries:
            known_ids.setdefault(entry.entry_id, entry)

    missing_ids = sorted(set(updates.keys()) - set(known_ids.keys()))
    if missing_ids and not args.ignore_missing:
        raise ValueError(f"対象 PO に存在しない ID が指定されました: {missing_ids[:10]}")

    # Optional Tier-0 safe normalization
    if args.normalize:
        for entry_id, fmap in list(updates.items()):
            ref_entry = known_ids.get(entry_id)
            if ref_entry is None:
                continue
            updates[entry_id] = {
                fname: normalize_translation(ref_entry.msgid, val)
                for fname, val in fmap.items()
            }

    # Stage updates in memory across ALL target POs and run Write-time Lint Gate!
    staged_docs: list[tuple[Path, str, int, PODocument]] = []
    applied_ids: set[str] = set()
    gate_diags: list[Diagnostic] = []

    for path, doc in docs:
        new_source, changed_count = doc.apply_updates(updates, replace=args.replace)
        new_doc = parse_po(new_source, path=path) if changed_count else doc
        staged_docs.append((path, new_source, changed_count, new_doc))
        for eid in updates:
            applied_entry = new_doc.get_by_id(eid)
            if applied_entry is not None:
                applied_ids.add(eid)
                gate_diags.extend(
                    lint_entry(
                        applied_entry,
                        file_name=path.name,
                        nplurals=new_doc.nplurals,
                        check_untranslated=False,
                    )
                )

    blocking_severities = {"error", "warning"} if args.strict else {"error"}
    if args.allow_mismatch:
        blocking = [
            d
            for d in gate_diags
            if d.severity in blocking_severities
            and d.rule not in ("E01_PLACEHOLDER", "E02_HTML_TAG")
        ]
    else:
        blocking = [d for d in gate_diags if d.severity in blocking_severities]

    if blocking:
        lines = ["適用時監査ゲートにより書き込みをブロックしました:"]
        for d in blocking[:25]:
            lines.append(f"  {d.format_line()}")
        raise ValueError("\n".join(lines))

    # Write atomically (includes msgfmt -c validation)
    total_updated_entries = 0
    for path, new_source, changed_count, _ in staged_docs:
        total_updated_entries += changed_count
        if changed_count and not args.dry_run:
            write_po_atomic(path, new_source)
        action = "確認 (dry-run)" if args.dry_run else "更新"
        print(f"{path}: {changed_count} エントリを{action}しました")

    non_blocking = [d for d in gate_diags if d not in blocking]
    if non_blocking:
        print(f"\n[監査メモ] 適用エントリに確認推奨項目が {len(non_blocking)} 件あります:")
        for d in non_blocking[:20]:
            print(f"  {d.format_line()}")
    return 0


# ---------------------------------------------------------------------------
# Subcommand 5: audit
# ---------------------------------------------------------------------------
def cmd_audit(args: argparse.Namespace) -> int:
    paths = _resolve_target_paths(args)
    docs = _load_target_docs(paths)
    changed_keys = _git_changed_keys(docs, args.base) if args.changed_only else None

    diags = lint_documents(
        docs,
        changed_keys_by_file=changed_keys,
        check_untranslated=not args.skip_untranslated,
    )

    # Also check msgfmt syntax per file
    for path, doc in docs:
        err = validate_with_msgfmt(doc.source, directory=path.parent)
        if err:
            diags.insert(
                0,
                Diagnostic(
                    severity="error",
                    rule="E00_MSGFMT",
                    file=path.name,
                    line=1,
                    entry_id="header",
                    msgctxt="",
                    field="po",
                    message=f"msgfmt 検証失敗: {err}",
                    msgid="",
                    msgstr="",
                ),
            )

    max_rank = SEVERITY_RANK[args.severity]
    filtered = [d for d in diags if SEVERITY_RANK[d.severity] <= max_rank]
    if args.rule:
        prefixes = tuple(r.strip().upper() for r in args.rule.split(",") if r.strip())
        filtered = [d for d in filtered if d.rule.upper().startswith(prefixes)]

    counts = {
        sev: sum(d.severity == sev for d in filtered)
        for sev in ("error", "warning", "review")
    }

    if args.json:
        print(
            json.dumps(
                {
                    "files": [str(p) for p in paths],
                    "changed_only": args.changed_only,
                    "counts": counts,
                    "total": len(filtered),
                    "diagnostics": [d.to_dict() for d in filtered],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(
            f"監査結果: error={counts['error']} | warning={counts['warning']} | review={counts['review']} (計 {len(filtered)} 件)"
        )
        shown = filtered if args.limit <= 0 else filtered[: args.limit]
        for d in shown:
            print(f"  {d.format_line()}")
        if args.limit > 0 and len(filtered) > args.limit:
            print(f"  ... 他 {len(filtered) - args.limit} 件 (`--limit 0` で全件表示)")

    return 1 if (counts["error"] + counts["warning"]) > 0 else 0


# ---------------------------------------------------------------------------
# Subcommand 6: review
# ---------------------------------------------------------------------------
def cmd_review(args: argparse.Namespace) -> int:
    paths = _resolve_target_paths(args)
    docs = _load_target_docs(paths)
    packet = build_aspect_slice(docs, args.aspect, limit=args.limit)
    if args.json:
        print(json.dumps(packet, ensure_ascii=False, indent=2))
        return 0

    print(f"=== Review Aspect: {packet['aspect']} ({packet['shown']}/{packet['total']} 件) ===")
    print(f"観点ガイド: {packet['guidance']}\n")
    if args.aspect == "terms":
        for item in packet["terms"]:
            print(f"* {item['term']} ({item['count']} 件)")
            for s in item["samples"]:
                print(f"    ({s['id']}) {s['file']}:{s['line']} | {s['msgid']!r} => {s['msgstr']!r}")
    else:
        for e in packet["entries"]:
            ctx = f" [{e['msgctxt']}]" if e.get("msgctxt") else ""
            print(f"- ({e['id']}) {e['file']}:{e['line']}{ctx}")
            print(f"    EN: {e['msgid']!r}")
            print(f"    JA: {e['msgstr']!r}")
    return 0


def _resolve_diff_base(
    path: Path,
    doc: PODocument,
    *,
    base: str | None = None,
    base_file: Path | None = None,
    only_new: bool = False,
) -> tuple[PODocument | None, str]:
    """Resolve the comparison base PODocument and human-readable label."""
    if base_file is not None:
        return parse_po_file(base_file), str(base_file)
    if base is not None:
        base_raw = git_base_source(path, base)
        base_doc = parse_po(base_raw, path=path) if base_raw is not None else None
        used_base = base if base_raw is not None else "(新規ファイル)"
        return base_doc, used_base

    # Auto-detect: try HEAD first (uncommitted changes); if 0 diff, compare against previous commit
    head_raw = git_base_source(path, "HEAD")
    head_doc = parse_po(head_raw, path=path) if head_raw is not None else None
    used_base = "HEAD" if head_raw is not None else "(新規ファイル)"
    diff_source, _, _ = doc.extract_diff_po(head_doc, only_new=only_new)
    if not diff_source and head_raw is not None:
        prev_sha = git_previous_commit_for_file(path)
        if prev_sha:
            prev_raw = git_base_source(path, prev_sha)
            if prev_raw is not None:
                prev_doc = parse_po(prev_raw, path=path)
                return prev_doc, f"{prev_sha} (直前コミット)"
    return head_doc, used_base


def _export_diff_pos(
    docs: list[tuple[Path, PODocument]],
    *,
    base: str | None = None,
    base_file: Path | None = None,
    out_dir: Path = Path("/tmp/wpja-diff"),
    output_path: Path | None = None,
    only_new: bool = False,
    fmt: str = "po",
    write_files: bool = True,
) -> list[dict]:
    """Export lossless diff-only PO files and/or Markdown diff tables."""
    if output_path is not None and len(docs) > 1:
        raise ValueError("-o / --output は単一 PO ファイル指定時のみ使用できます (複数ファイルは --out-dir を使用)")
    if output_path is not None and fmt == "both":
        raise ValueError("--format both では -o / --output ではなく --out-dir を使用してください")
    if base_file is not None and len(docs) > 1:
        raise ValueError("--base-file は単一 PO ファイル指定時のみ使用できます")

    results: list[dict] = []
    for path, doc in docs:
        base_doc, used_base = _resolve_diff_base(
            path, doc, base=base, base_file=base_file, only_new=only_new
        )

        diff_source = ""
        md_text = ""
        new_cnt = 0
        mod_cnt = 0

        if fmt in ("po", "both"):
            diff_source, new_cnt, mod_cnt = doc.extract_diff_po(base_doc, only_new=only_new)
        if fmt in ("md", "both"):
            md_text, md_new, md_mod = doc.format_diff_markdown(
                base_doc, only_new=only_new, title=path.name, base_label=used_base
            )
            if fmt == "md":
                new_cnt, mod_cnt = md_new, md_mod

        total_diff = new_cnt + mod_cnt
        if total_diff == 0:
            results.append(
                {
                    "source": str(path),
                    "base": used_base,
                    "output": None,
                    "md_output": None,
                    "count": 0,
                    "new": 0,
                    "modified": 0,
                }
            )
            continue

        row: dict = {
            "source": str(path),
            "base": used_base,
            "output": None,
            "md_output": None,
            "count": total_diff,
            "new": new_cnt,
            "modified": mod_cnt,
        }

        if fmt in ("po", "both"):
            if write_files:
                po_dest = output_path if (output_path is not None and fmt == "po") else (out_dir / f"{path.stem}-diff.po")
                po_dest.parent.mkdir(parents=True, exist_ok=True)
                write_po_atomic(po_dest, diff_source)
                row["output"] = str(po_dest.resolve())
                row["markdown_link"] = f"[{po_dest.name}]({po_dest.resolve().as_posix()})"
            else:
                row["po_text"] = diff_source

        if fmt in ("md", "both"):
            if write_files:
                md_dest = output_path if (output_path is not None and fmt == "md") else (out_dir / f"{path.stem}-diff.md")
                md_dest.parent.mkdir(parents=True, exist_ok=True)
                md_dest.write_text(md_text, encoding="utf-8")
                row["md_output"] = str(md_dest.resolve())
                row["md_markdown_link"] = f"[{md_dest.name}]({md_dest.resolve().as_posix()})"
            else:
                row["markdown"] = md_text

        results.append(row)
    return results


# ---------------------------------------------------------------------------
# Subcommand 7: finish
# ---------------------------------------------------------------------------
def cmd_finish(args: argparse.Namespace) -> int:
    paths = _resolve_target_paths(args)
    docs = _load_target_docs(paths)

    problems: list[str] = []
    for path, doc in docs:
        err = validate_with_msgfmt(doc.source, directory=path.parent)
        if err:
            problems.append(f"{path.name}: msgfmt エラー: {err}")
        if not args.no_git_check:
            pres_err = verify_source_preservation(path, args.base)
            if pres_err:
                problems.append(f"{path.name}: {pres_err}")

    diags = lint_documents(docs, check_untranslated=not args.allow_untranslated)
    errors = [d for d in diags if d.severity == "error"]
    warnings = [d for d in diags if d.severity == "warning"]

    for d in errors[:20]:
        problems.append(d.format_line())
    if args.strict:
        for d in warnings[:20]:
            problems.append(d.format_line())

    if problems:
        if args.json:
            print(json.dumps({"ok": False, "problems": problems}, ensure_ascii=False, indent=2))
        else:
            print("NG: 最終検証を通過しませんでした:")
            for p in problems:
                print(f"  - {p}")
        return 1

    diff_results: list[dict] = []
    if getattr(args, "export_diff", False) or getattr(args, "diff_dir", None):
        diff_dir = Path(args.diff_dir) if getattr(args, "diff_dir", None) else Path("/tmp/wpja-diff")
        diff_results = _export_diff_pos(
            docs,
            base=args.base if args.base != "HEAD" else None,
            out_dir=diff_dir,
            fmt="both",
        )

    commit_sha = None
    if args.commit:
        label = args.slug or paths[0].stem
        msg = args.message or f"{label} の日本語訳を更新"
        commit_sha = commit_only_files(paths, msg)

    summaries = [_summarize_doc(path, doc) for path, doc in docs]
    md_links = [f"[{path.name}]({path.resolve().as_posix()})" for path in paths]
    links = build_plugin_links(validate_slug(args.slug), args.locale) if args.slug else {}

    if args.json:
        payload = {
            "ok": True,
            "warnings": len(warnings),
            "commit": commit_sha,
            "files": summaries,
            "markdown_links": md_links,
            "links": links,
        }
        if diff_results:
            payload["diff_pos"] = diff_results
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print("OK: 構文・原文保護・翻訳完了の検証をすべて通過しました")
    if warnings:
        print(f"  (スタイル警告残件: {len(warnings)} 件 — `wpja audit` で確認可能)")
    if commit_sha:
        print(f"コミット完了: {commit_sha}")
    print("\n成果物リンク:")
    for link, row in zip(md_links, summaries):
        print(f"- {link} ({row['translated']}/{row['total']}, {row['percent']}%)")
    for drow in diff_results:
        if drow.get("output"):
            print(
                f"- 差分 PO: {drow['markdown_link']} "
                f"(計 {drow['count']} 件: 新規 {drow['new']} / 修正 {drow['modified']}, 比較元: {drow['base']})"
            )
        if drow.get("md_output"):
            print(f"- 差分表 (MD): {drow['md_markdown_link']}")
    if links:
        print(f"- [日本語翻訳状況ページ]({links['glotpress_locale']})")
    return 0


# ---------------------------------------------------------------------------
# Subcommand 8: diff-po
# ---------------------------------------------------------------------------
def cmd_diff_po(args: argparse.Namespace) -> int:
    paths = _resolve_target_paths(args)
    docs = _load_target_docs(paths)
    fmt = getattr(args, "format", "po")
    to_stdout = getattr(args, "stdout", False)
    if to_stdout and fmt == "both":
        raise ValueError("--stdout は --format po または --format md と組み合わせてください")

    results = _export_diff_pos(
        docs,
        base=args.base,
        base_file=Path(args.base_file) if args.base_file else None,
        out_dir=Path(args.out_dir),
        output_path=Path(args.output) if args.output else None,
        only_new=args.only_new,
        fmt=fmt,
        write_files=not to_stdout,
    )
    if args.json:
        print(json.dumps({"diff_pos": results}, ensure_ascii=False, indent=2))
        return 0

    if to_stdout:
        chunks = [
            row["markdown"] if fmt == "md" else row["po_text"]
            for row in results
            if row["count"] > 0
        ]
        if chunks:
            print("\n".join(chunks), end="" if chunks[-1].endswith("\n") else "\n")
        else:
            print("差分なし")
        return 0

    for row in results:
        if row["count"] == 0:
            print(f"- {row['source']}: 差分なし (比較元: {row['base']})")
            continue
        if row.get("output"):
            print(
                f"- {row['markdown_link']} "
                f"(計 {row['count']} 件: 新規 {row['new']} / 修正 {row['modified']}, 比較元: {row['base']})"
            )
        if row.get("md_output"):
            print(
                f"- {row['md_markdown_link']} "
                f"(計 {row['count']} 件: 新規 {row['new']} / 修正 {row['modified']}, 比較元: {row['base']})"
            )
    return 0


# ---------------------------------------------------------------------------
# Argument Parser Builder
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wpja",
        description="WordPress.org 日本語 PO 翻訳・監査統合 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # inspect
    p_ins = sub.add_parser("inspect", help="スラッグ解決・翻訳統計・ローカル状態・リンク一括確認")
    p_ins.add_argument("plugin", help="スラッグ、URL、またはプラグイン名")
    p_ins.add_argument("--po-dir", type=Path, default=Path("po"))
    p_ins.add_argument("--locale", default="ja")
    p_ins.add_argument("--set", dest="translation_set", default="default")
    p_ins.add_argument("--offline", action="store_true", help="HTTP 通信を行わない")
    p_ins.add_argument("--html-file", type=Path, help="保存済み HTML から統計を解析")
    p_ins.add_argument("--json", action="store_true")
    p_ins.set_defaults(func=cmd_inspect)

    # sync
    p_sync = sub.add_parser("sync", help="GlotPress から PO を取得・検証・即時コミット")
    p_sync.add_argument("slug", help="確定したプラグインスラッグ")
    p_sync.add_argument("-p", "--projects", required=True, help="stable,stable-readme,dev,dev-readme")
    p_sync.add_argument("--po-dir", type=Path, default=Path("po"))
    p_sync.add_argument("--locale", default="ja")
    p_sync.add_argument("--set", dest="translation_set", default="default")
    p_sync.add_argument("--status", choices=EXPORT_STATUSES, default="all")
    p_sync.add_argument("--delay", type=float, default=0.5)
    p_sync.add_argument("--overwrite", action="store_true")
    p_sync.add_argument("--no-commit", action="store_true")
    p_sync.add_argument("--json", action="store_true")
    p_sync.set_defaults(func=cmd_sync)

    # batch
    p_batch = sub.add_parser("batch", help="重複統合・用語集・翻訳メモリ注入済みワークパケット出力")
    _add_target_args(p_batch)
    p_batch.add_argument(
        "--mode",
        choices=("todo", "untranslated", "flagged", "all"),
        default="todo",
        help="抽出対象 (既定: todo = 未翻訳 + 指摘あり)",
    )
    p_batch.add_argument(
        "--min-severity",
        choices=("error", "warning", "review"),
        default="warning",
        help="flagged 抽出時の最低重要度 (既定: warning)",
    )
    p_batch.add_argument("--format", choices=("packet", "map"), default="packet")
    p_batch.add_argument("--prefill-exact", action="store_true", help="完全一致 TM を下書き充填")
    p_batch.add_argument("--tm-dir", action="append", help="追加の翻訳メモリ PO ディレクトリ")
    p_batch.add_argument("--limit", type=int, default=0, help="最大出力件数 (0=無制限)")
    p_batch.add_argument("-o", "--output", help="出力先ファイルパス (- で標準出力)")
    p_batch.set_defaults(func=cmd_batch)

    # apply
    p_app = sub.add_parser("apply", help="短縮 ID マップで全対象 PO へ一括安全反映 + 即時監査ゲート")
    _add_target_args(p_app)
    p_app.add_argument("translations", help="翻訳 JSON ファイルパス (標準入力は -)")
    p_app.add_argument("--replace", action="store_true", help="既存訳の上書き更新を許可")
    p_app.add_argument("--normalize", action="store_true", help="安全な記号・空白正規化 (～→〜 等) を適用")
    p_app.add_argument("--strict", action="store_true", help="warning も書き込みブロック対象にする")
    p_app.add_argument("--allow-mismatch", action="store_true", help="意図的なタグ/プレースホルダー差異を許可")
    p_app.add_argument("--ignore-missing", action="store_true", help="存在しない ID を無視")
    p_app.add_argument("--dry-run", action="store_true")
    p_app.set_defaults(func=cmd_apply)

    # audit
    p_aud = sub.add_parser("audit", help="3階層 (error/warning/review) の高速 PO 監査")
    _add_target_args(p_aud)
    p_aud.add_argument("--changed-only", action="store_true", help="Git 比較元からの変更分のみ監査")
    p_aud.add_argument("--base", default="HEAD", help="Git 比較元リビジョン (既定: HEAD)")
    p_aud.add_argument(
        "--severity",
        choices=("error", "warning", "review"),
        default="review",
        help="表示する最低重要度 (既定: review = 全階層)",
    )
    p_aud.add_argument("--rule", help="ルール ID 前方一致フィルター (例: W03,E01)")
    p_aud.add_argument("--skip-untranslated", action="store_true")
    p_aud.add_argument("--limit", type=int, default=40, help="表示上限 (0=無制限)")
    p_aud.add_argument("--json", action="store_true")
    p_aud.set_defaults(func=cmd_audit)

    # review
    p_rev = sub.add_parser("review", help="多 pass 監査 (N回チェック) 向けの観点別スライス抽出")
    _add_target_args(p_rev)
    p_rev.add_argument(
        "--aspect",
        choices=("ui", "changelog", "faq", "long", "terms"),
        required=True,
        help="抽出観点",
    )
    p_rev.add_argument("--limit", type=int, default=80)
    p_rev.add_argument("--json", action="store_true")
    p_rev.set_defaults(func=cmd_review)

    # finish
    p_fin = sub.add_parser("finish", help="最終検証・原文非破壊チェック・PO 限定コミット・リンク出力")
    _add_target_args(p_fin)
    p_fin.add_argument("--base", default="HEAD")
    p_fin.add_argument("--allow-untranslated", action="store_true")
    p_fin.add_argument("--no-git-check", action="store_true")
    p_fin.add_argument("--strict", action="store_true", help="warning 残件も NG とする")
    p_fin.add_argument("--commit", action="store_true", help="検証通過後に変更 PO のみコミット")
    p_fin.add_argument("-m", "--message", help="コミットメッセージ")
    p_fin.add_argument("--export-diff", action="store_true", help="差分のみの PO ファイルと差分 Markdown 表も出力 (/tmp/wpja-diff)")
    p_fin.add_argument("--diff-dir", help="差分 PO・差分表の出力先ディレクトリ (指定時は自動で出力)")
    p_fin.add_argument("--json", action="store_true")
    p_fin.set_defaults(func=cmd_finish)

    # diff-po
    p_dif = sub.add_parser("diff-po", help="新規翻訳・変更エントリのみを含む差分 PO または差分 Markdown 表を出力")
    _add_target_args(p_dif)
    p_dif.add_argument("--base", default=None, help="Git 比較元リビジョン (省略時は作業ツリー vs HEAD、変更なしなら直前コミットと自動比較)")
    p_dif.add_argument("--base-file", help="Git を使わず直接比較するベース PO ファイルパス")
    p_dif.add_argument("--out-dir", default="/tmp/wpja-diff", help="出力先ディレクトリ (既定: /tmp/wpja-diff)")
    p_dif.add_argument("-o", "--output", help="単一 PO 指定時の出力先ファイルパス")
    p_dif.add_argument("--only-new", action="store_true", help="新規翻訳エントリのみ抽出 (既存訳の修正は除外)")
    p_dif.add_argument("--format", choices=["po", "md", "both"], default="po", help="出力形式: po (既定), md (Markdown表), both (両方)")
    p_dif.add_argument("--stdout", action="store_true", help="ファイルに書かず標準出力へ直接出力 (--format md / po 用)")
    p_dif.add_argument("--json", action="store_true")
    p_dif.set_defaults(func=cmd_diff_po)

    # glossary
    p_gl = sub.add_parser("glossary", help="SQLite 用語集 (Locale / Project) の同期・高速検索・統計確認")
    p_gl.add_argument("query", nargs="?", help="検索キーワード (英語または日本語の部分一致)")
    p_gl.add_argument("--slug", default="", help="プロジェクト用語集の対象スラッグ/パス (例: ai, woocommerce, meta/playground)")
    p_gl.add_argument("--sync", action="store_true", help="WordPress.org から最新用語集を SQLite へ同期 (--slug 指定時は Project、省略時は Locale)")
    p_gl.add_argument("--locale", default="ja", help="ロケール (既定: ja)")
    p_gl.add_argument("--set", dest="translation_set", default="default")
    p_gl.add_argument("--db", help="SQLite DB パス (既定: ~/.cache/wpja/glossary.sqlite3 / 環境変数 WPJA_GLOSSARY_DB)")
    p_gl.add_argument("--output-csv", help="Locale 同期時に CSV ファイルも書き出すパス")
    p_gl.add_argument("--stats", action="store_true", help="SQLite に保存された用語集の統計と同期済みソース一覧を表示")
    p_gl.add_argument("--json", action="store_true")
    p_gl.set_defaults(func=cmd_glossary)

    return parser


def cmd_glossary(args: argparse.Namespace) -> int:
    db_path = Path(args.db) if args.db else resolve_glossary_db_path()
    slug = (args.slug or "").strip()

    if args.sync:
        if slug:
            res = sync_project_glossary(
                slug,
                db_path=db_path,
                locale=args.locale,
                translation_set=args.translation_set,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"Project glossary 同期完了 ({slug}) -> {res['db_path']}")
                for sub in res["subprojects"]:
                    print(f"  - {sub['subproject']}: {sub['status']} ({sub['rows']} 行) {sub['url']}")
            return 0

        csv_dest = Path(args.output_csv) if args.output_csv else None
        res = sync_official_glossary(
            dest=csv_dest,
            db_path=db_path,
            locale=args.locale,
            translation_set=args.translation_set,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(
                f"Locale glossary 同期完了 ({res['locale']}/{res['translation_set']}): "
                f"{res['rows']} 行 -> {res['db_path']}"
            )
        return 0

    if args.stats or not args.query:
        stats = glossary_stats(slug=slug, db_path=db_path)
        if args.json:
            print(json.dumps(stats, ensure_ascii=False, indent=2))
        else:
            print(f"SQLite DB: {stats['db_path']}")
            scope_label = f" + project:{slug} ({stats['project_terms']} 語)" if slug else ""
            print(
                f"統合用語集: {stats['merged_total_terms']} 語 "
                f"(locale: {stats['locale_terms']} 語{scope_label} / "
                f"warning 照合: {stats['strict_warning_terms']} 語 / "
                f"review 照合: {stats['review_check_terms']} 語 / "
                f"禁止表記パターン: {stats['banned_ja_patterns']} 件)"
            )
            if stats["sources"]:
                print("\n保存済み用語集ソース:")
                for s in stats["sources"]:
                    name = (
                        f"{s['scope']}:{s['locale']}/{s['translation_set']}"
                        if s["scope"] == "locale"
                        else f"{s['scope']}:{s['slug']}/{s['subproject'] or 'root'}"
                    )
                    print(f"  - {name}: {s['entry_count']} 行 (synced: {s['synced_at'][:19]})")
        return 0

    # Instant SQLite search + curated rule lookup
    db_hits = search_glossary_db(
        args.query,
        slug=slug,
        db_path=db_path,
        locale=args.locale,
        translation_set=args.translation_set,
    )
    if args.json:
        print(
            json.dumps(
                {"query": args.query, "slug": slug, "count": len(db_hits), "matches": db_hits},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        scope_desc = f" (locale + project:{slug})" if slug else " (all SQLite sources)"
        print(f"用語集検索 '{args.query}'{scope_desc}: {len(db_hits)} 件")
        for h in db_hits:
            src = (
                "locale"
                if h["scope"] == "locale"
                else f"project:{h['slug']}/{h['subproject'] or 'root'}"
            )
            desc = f" — {h['description']}" if h["description"] else ""
            print(f"  [{src}] {h['en']} => {h['ja']}{desc}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as err:
        print(f"エラー: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
