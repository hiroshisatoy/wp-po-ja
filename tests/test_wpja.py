"""Comprehensive unit and end-to-end CLI tests for wpja (zero external dependencies)."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from wpja.cli import main as cli_main
from wpja.cst import compute_entry_id, parse_po, strip_non_header_msgstr
from wpja.glossary import match_glossary_for_source
from wpja.glotpress import parse_statistics_html, resolve_slug
from wpja.linter import lint_documents, lint_entry, normalize_translation
from wpja.review import build_aspect_slice
from wpja.tm import TranslationMemory

SAMPLE_HEADER = (
    'msgid ""\n'
    'msgstr ""\n'
    '"Project-Id-Version: Plugins - Sample - Stable (latest release)\\n"\n'
    '"Content-Type: text/plain; charset=UTF-8\\n"\n'
    '"Plural-Forms: nplurals=1; plural=0;\\n"\n'
)


class CSTTests(unittest.TestCase):
    def test_lossless_parse_and_multiline_update_preserves_non_msgstr_bytes(self):
        source = (
            SAMPLE_HEADER
            + "\n"
            + "#. translators: %s is user name\n"
            + "#: includes/admin.php:42\n"
            + "#, php-format, gp-priority: high\n"
            + 'msgctxt "greeting"\n'
            + 'msgid ""\n'
            + '"Hello %s,\\n"\n'
            + '"Welcome back!"\n'
            + 'msgstr ""\n'
            + "\n"
            + 'msgid "One item"\n'
            + 'msgid_plural "%d items"\n'
            + 'msgstr[0] ""\n'
            + "\n"
            + '#~ msgid "Obsolete"\n'
            + '#~ msgstr "廃止"\n'
        )
        doc = parse_po(source)
        self.assertEqual(doc.nplurals, 1)
        self.assertEqual(doc.obsolete_count, 1)
        self.assertEqual(len(doc.entries), 2)

        e1, e2 = doc.entries
        self.assertEqual(e1.msgctxt, "greeting")
        self.assertEqual(e1.msgid, "Hello %s,\nWelcome back!")
        self.assertEqual(e1.priority, "high")
        self.assertIn("translators: %s is user name", e1.extracted_comments[0])

        updated_src, changed = doc.apply_updates(
            {
                e1.entry_id: {"msgstr": 'こんにちは %s さん、\n"ようこそ" !'},
                e2.entry_id: {"msgstr[0]": "%d件の項目"},
            }
        )
        self.assertEqual(changed, 2)
        self.assertEqual(
            strip_non_header_msgstr(source),
            strip_non_header_msgstr(updated_src),
        )
        reparsed = parse_po(updated_src)
        self.assertEqual(
            reparsed.get_by_id(e1.entry_id).msgstr,
            'こんにちは %s さん、\n"ようこそ" !',
        )
        self.assertEqual(reparsed.get_by_id(e2.entry_id).msgstr_plural[0], "%d件の項目")

        # Refuses overwrite without replace=True
        with self.assertRaisesRegex(ValueError, "--replace"):
            reparsed.apply_updates({e2.entry_id: {"msgstr[0]": "%d個の項目"}}, replace=False)

    def test_extract_diff_po_lossless_and_only_new(self):
        base_src = (
            SAMPLE_HEADER
            + "\n"
            + "#. keep this comment\n"
            + 'msgid "Keep"\n'
            + 'msgstr "維持"\n'
            + "\n"
            + 'msgid "Edit me"\n'
            + 'msgstr "旧訳"\n'
            + "\n"
            + 'msgid "New string"\n'
            + 'msgstr ""\n'
        )
        base_doc = parse_po(base_src)
        e_edit = base_doc.entries[1]
        e_new = base_doc.entries[2]
        updated_src, _ = base_doc.apply_updates(
            {
                e_edit.entry_id: {"msgstr": "新訳"},
                e_new.entry_id: {"msgstr": "新規翻訳"},
            },
            replace=True,
        )
        updated_doc = parse_po(updated_src)

        diff_all, new_cnt, mod_cnt = updated_doc.extract_diff_po(base_doc)
        self.assertEqual((new_cnt, mod_cnt), (1, 1))
        diff_parsed = parse_po(diff_all)
        self.assertEqual(diff_parsed.metadata.get("Plural-Forms"), "nplurals=1; plural=0;")
        self.assertEqual([e.msgid for e in diff_parsed.entries], ["Edit me", "New string"])

        diff_new_only, new_cnt2, mod_cnt2 = updated_doc.extract_diff_po(base_doc, only_new=True)
        self.assertEqual((new_cnt2, mod_cnt2), (1, 0))
        self.assertEqual([e.msgid for e in parse_po(diff_new_only).entries], ["New string"])

        # CLI diff-po with --base-file
        with tempfile.TemporaryDirectory() as tmp:
            base_p = Path(tmp) / "base.po"
            cur_p = Path(tmp) / "cur.po"
            out_p = Path(tmp) / "out-diff.po"
            base_p.write_text(base_src, encoding="utf-8")
            cur_p.write_text(updated_src, encoding="utf-8")
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                code = cli_main(
                    ["diff-po", str(cur_p), "--base-file", str(base_p), "-o", str(out_p)]
                )
            self.assertEqual(code, 0)
            self.assertTrue(out_p.is_file())
            self.assertEqual(len(parse_po(out_p.read_text(encoding="utf-8")).entries), 2)

    def test_format_diff_markdown_and_cli_options(self):
        base_src = (
            SAMPLE_HEADER
            + "\n"
            + 'msgid "Keep"\n'
            + 'msgstr "維持"\n'
            + "\n"
            + 'msgctxt "button"\n'
            + 'msgid "Save | <code>v1</code>"\n'
            + 'msgstr "保存 | 旧"\n'
            + "\n"
            + 'msgid "Line 1\\nLine 2"\n'
            + 'msgstr ""\n'
        )
        base_doc = parse_po(base_src)
        e_edit = base_doc.entries[1]
        e_new = base_doc.entries[2]
        updated_src, _ = base_doc.apply_updates(
            {
                e_edit.entry_id: {"msgstr": "保存 | 新"},
                e_new.entry_id: {"msgstr": "1行目\n2行目"},
            },
            replace=True,
        )
        updated_doc = parse_po(updated_src)

        md_text, new_cnt, mod_cnt = updated_doc.format_diff_markdown(
            base_doc, title="sample.po", base_label="HEAD"
        )
        self.assertEqual((new_cnt, mod_cnt), (1, 1))
        self.assertIn("### 新規翻訳（1 件）", md_text)
        self.assertIn("### 既存訳の修正（1 件）", md_text)
        self.assertIn("Line 1<br>Line 2", md_text)
        self.assertIn("1行目<br>2行目", md_text)
        self.assertIn("[button] Save \\| &lt;code&gt;v1&lt;/code&gt;", md_text)
        self.assertIn("保存 \\| 旧", md_text)
        self.assertIn("保存 \\| 新", md_text)

        # CLI --format md --stdout and --format both
        with tempfile.TemporaryDirectory() as tmp:
            base_p = Path(tmp) / "base.po"
            cur_p = Path(tmp) / "sample.po"
            out_dir = Path(tmp) / "out"
            base_p.write_text(base_src, encoding="utf-8")
            cur_p.write_text(updated_src, encoding="utf-8")

            stdout_buf = io.StringIO()
            with redirect_stdout(stdout_buf):
                code = cli_main(
                    [
                        "diff-po",
                        str(cur_p),
                        "--base-file",
                        str(base_p),
                        "--format",
                        "md",
                        "--stdout",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertIn("### 新規翻訳（1 件）", stdout_buf.getvalue())
            self.assertIn("### 既存訳の修正（1 件）", stdout_buf.getvalue())

            both_buf = io.StringIO()
            with redirect_stdout(both_buf):
                code2 = cli_main(
                    [
                        "diff-po",
                        str(cur_p),
                        "--base-file",
                        str(base_p),
                        "--format",
                        "both",
                        "--out-dir",
                        str(out_dir),
                    ]
                )
            self.assertEqual(code2, 0)
            self.assertTrue((out_dir / "sample-diff.po").is_file())
            self.assertTrue((out_dir / "sample-diff.md").is_file())
            self.assertIn("sample-diff.md", both_buf.getvalue())


class GlossaryAndTMTests(unittest.TestCase):
    def test_dynamic_per_entry_glossary_injection(self):
        hits = match_glossary_for_source(
            "Sorry, your browser or role is not allowed to access this device."
        )
        self.assertIn("Sorry,", hits)
        self.assertIn("browser", hits)
        self.assertEqual(hits["role"], "権限グループ")
        self.assertEqual(hits["device"], "端末")
        self.assertIn("is not allowed to", hits)
        # Unrelated glossary terms are NOT injected
        self.assertNotIn("taxonomy", hits)
        self.assertNotIn("Gutenberg", hits)

        # Official bundled WordPress.org JA CSV terms are also injected
        csv_hits = match_glossary_for_source(
            "Check Screen Options and Bulk Actions in the admin bar for this Custom Post Type."
        )
        self.assertIn("Screen Options", csv_hits)
        self.assertIn("Bulk Actions", csv_hits)
        self.assertIn("admin bar", csv_hits)
        self.assertIn("Custom Post Type", csv_hits)

    def test_official_glossary_en_to_ja_compliance_checks(self):
        # Tier 2 (warning): unambiguous official terms missing in msgstr
        for en, bad_ja, good_ja in (
            ("Set Featured Image", "注目画像を設定", "アイキャッチ画像を設定"),
            ("Update permalink", "固定リンクを更新", "パーマリンクを更新"),
            ("Open Media Library", "メディア庫を開く", "メディアライブラリを開く"),
            (
                'Ask in <a href="https://wordpress.slack.com/">WordPress Slack</a>.',
                '<a href="https://wordpress.slack.com/">ワードプレス Slack</a> で質問。',
                '<a href="https://wordpress.slack.com/">WordPress Slack</a> で質問。',
            ),
        ):
            doc_bad = parse_po(SAMPLE_HEADER + f'\nmsgid "{en}"\nmsgstr "{bad_ja}"\n')
            bad_rules = [d.rule for d in lint_entry(doc_bad.entries[0], file_name="t.po")]
            self.assertIn("W01_GLOSSARY_MISSING", bad_rules, (en, bad_ja))

            doc_good = parse_po(SAMPLE_HEADER + f'\nmsgid "{en}"\nmsgstr "{good_ja}"\n')
            good_rules = [d.rule for d in lint_entry(doc_good.entries[0], file_name="t.po")]
            self.assertNotIn("W01_GLOSSARY_MISSING", good_rules, (en, good_ja))

        # Tier 3 (review): SQLite-driven official locale terms (including 'network' -> 'サイトネットワーク')
        doc_rev = parse_po(SAMPLE_HEADER + '\nmsgid "Select user role"\nmsgstr "役割を選択"\n')
        rev_rules = [d.rule for d in lint_entry(doc_rev.entries[0], file_name="t.po")]
        self.assertIn("R05_GLOSSARY_CHECK", rev_rules)

        doc_net_bad = parse_po(
            SAMPLE_HEADER + '\nmsgid "Manage options for this network."\nmsgstr "このネットワークの設定を管理します。"\n'
        )
        self.assertIn(
            "R05_GLOSSARY_CHECK",
            [d.rule for d in lint_entry(doc_net_bad.entries[0], file_name="t.po")],
        )
        doc_net_good = parse_po(
            SAMPLE_HEADER + '\nmsgid "Manage options for this network."\nmsgstr "このサイトネットワークの設定を管理します。"\n'
        )
        self.assertEqual(lint_entry(doc_net_good.entries[0], file_name="t.po"), [])

        # Deduplication: JA_BANNED_TERMS already catches 'ブラウザ', so W01_GLOSSARY_MISSING does not double-fire
        doc_dup = parse_po(SAMPLE_HEADER + '\nmsgid "Open browser"\nmsgstr "ブラウザを開く"\n')
        dup_rules = [d.rule for d in lint_entry(doc_dup.entries[0], file_name="t.po")]
        self.assertIn("W01_GLOSSARY", dup_rules)
        self.assertNotIn("W01_GLOSSARY_MISSING", dup_rules)

        # Metadata plugin name entries are never translated and must not trigger W01_GLOSSARY_MISSING
        doc_meta = parse_po(
            SAMPLE_HEADER
            + '\n#. Plugin Name of the plugin\nmsgid "AI Provider for Anthropic"\nmsgstr "AI Provider for Anthropic"\n'
        )
        self.assertEqual(lint_entry(doc_meta.entries[0], file_name="t.po"), [])

    def test_sqlite_locale_and_project_glossary_override(self):
        from wpja.glossary import clear_glossary_caches, check_glossary_compliance
        from wpja.glossary_db import (
            ensure_db_seeded,
            infer_project_slug_from_filename,
            search_glossary_db,
            upsert_glossary_rows,
        )

        self.assertEqual(
            infer_project_slug_from_filename("wp-plugins-presence-api-stable-ja.po"),
            "presence-api",
        )
        self.assertEqual(
            infer_project_slug_from_filename("wp-plugins-ai-stable-readme-ja.po"),
            "ai",
        )
        self.assertEqual(
            infer_project_slug_from_filename("meta-playground-ja.po"),
            "meta/playground",
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "glossary.sqlite3"
            ensure_db_seeded(db_path)

            # Insert a plugin-specific project glossary for 'woocommerce'
            upsert_glossary_rows(
                db_path,
                scope="project",
                locale="ja",
                translation_set="default",
                slug="woocommerce",
                subproject="dev",
                source_url="https://example.test/woo",
                rows=[
                    {"en": "product", "ja": "商品", "pos": "noun", "description": "Woo term"},
                    {"en": "Editorial Note", "ja": "修正案ノート", "pos": "noun", "description": ""},
                ],
            )
            clear_glossary_caches()

            # Project glossary hints are injected only when slug matches
            woo_hints = match_glossary_for_source(
                "Add a new product and Editorial Note", slug="woocommerce", db_path=db_path
            )
            self.assertIn("product", woo_hints)
            self.assertIn("project:woocommerce", woo_hints["product"])
            self.assertIn("Editorial Note", woo_hints)

            other_hints = match_glossary_for_source(
                "Add a new product", slug="other-plugin", db_path=db_path
            )
            self.assertNotIn("product", other_hints)

            # Compliance check enforces project glossary for matching slug
            bad = check_glossary_compliance(
                "Add a new product", "新しい製品を追加", slug="woocommerce", db_path=db_path
            )
            self.assertTrue(any(m.en == "product" and m.rule == "R05_GLOSSARY_CHECK" for m in bad))
            good = check_glossary_compliance(
                "Add a new product", "新しい商品を追加", slug="woocommerce", db_path=db_path
            )
            self.assertFalse(any(m.en == "product" for m in good))

            # Instant SQLite search finds both project and locale entries
            hits = search_glossary_db("product", slug="woocommerce", db_path=db_path)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["ja"], "商品")
            self.assertEqual(hits[0]["scope"], "project")

    def test_tm_exact_priority_and_similarity(self):
        stable = parse_po(
            SAMPLE_HEADER
            + '\nmsgid "Settings"\nmsgstr "設定"\n'
            + '\nmsgid "Wait for the discard to finish before updating the ticket."\n'
            + 'msgstr "チケットを更新する前に、破棄処理が完了するまでお待ちください。"\n'
        )
        readme = parse_po(SAMPLE_HEADER + '\nmsgid "Settings"\nmsgstr "設定画面"\n')

        tm = TranslationMemory()
        tm.add_document(readme, "wp-plugins-foo-stable-readme-ja.po", local_plugin=True)
        tm.add_document(stable, "wp-plugins-foo-stable-ja.po", local_plugin=True)

        # `stable` code PO always wins over `stable-readme`
        exact = tm.lookup_exact(("", "Settings", ""))
        self.assertEqual(exact[0].msgstr, "設定")
        self.assertEqual(exact[0].source, "wp-plugins-foo-stable-ja.po")

        # Similarity finds sibling sentence
        sim = tm.lookup_similar("Wait for the discard to finish before updating the issue.")
        self.assertTrue(sim)
        self.assertIn("破棄処理が完了するまでお待ちください", sim[0].msgstr)


class LinterAndNormalizerTests(unittest.TestCase):
    def _single_entry_diags(
        self,
        msgid: str,
        msgstr: str,
        *,
        comment: str = "",
        msgid_plural: str = "",
        msgstr_plural: dict[int, str] | None = None,
    ):
        if msgid_plural:
            pl_lines = "\n".join(
                f'msgstr[{k}] "{v}"' for k, v in (msgstr_plural or {0: msgstr}).items()
            )
            body = f'msgid "{msgid}"\nmsgid_plural "{msgid_plural}"\n{pl_lines}\n'
        else:
            body = f'msgid "{msgid}"\nmsgstr "{msgstr}"\n'
        cmt = f"#. {comment}\n" if comment else ""
        doc = parse_po(SAMPLE_HEADER + "\n" + cmt + body)
        return lint_entry(doc.entries[0], file_name="sample.po", nplurals=1)

    def test_tier1_errors_fullwidth_placeholders_html_and_extra_plural(self):
        # Fullwidth characters
        for ch in "（）＆～！？：Ａｚ０９￥　":
            diags = self._single_entry_diags("Example", f"例{ch}")
            self.assertTrue(any(d.rule == "E04_FULLWIDTH" for d in diags), ch)

        # Placeholder mismatch
        diags = self._single_entry_diags("Hello %1$s and %2$s", "こんにちは %1$s")
        self.assertTrue(any(d.rule == "E01_PLACEHOLDER" for d in diags))

        # HTML tag mismatch
        diags = self._single_entry_diags("Click <strong>here</strong>", "ここをクリック")
        self.assertTrue(any(d.rule == "E02_HTML_TAG" for d in diags))

        # Extra plural in Japanese nplurals=1
        diags = self._single_entry_diags(
            "One",
            "",
            msgid_plural="Many",
            msgstr_plural={0: "1件", 1: "複数件"},
        )
        self.assertTrue(any(d.rule == "E03_EXTRA_PLURAL" for d in diags))

    def test_tier2_warnings_spacing_punctuation_and_protected_code(self):
        for bad, expected_rule in (
            ("PHPエラーログ", "W03_EN_JA_SPACE"),
            ("1 時間", "W03_NUMBER_UNIT_SPACE"),
            ("PR #%d の状態", "W03_HASH_SPACE"),
            ("設定 : 値", "W03_COLON_SPACE"),
            ("準備できましたか?", "W02_QMARK_SPACE"),
            ("説明(補足)です。", "W02_PAREN_OUTER_SPACE"),
            ("( 例: WordPress )", "W02_PAREN_INNER_SPACE"),
            ("(説明。)", "W02_PAREN_PERIOD_INSIDE"),
            ("エラー (%s) 。", "W02_JP_PUNCT_SPACE"),
            ("1~10件", "W02_ASCII_TILDE_RANGE"),
            ("デバイスを選択", "W01_GLOSSARY"),
        ):
            with self.subTest(bad=bad):
                diags = self._single_entry_diags("Source (%s)", bad)
                self.assertTrue(
                    any(d.rule == expected_rule for d in diags),
                    f"{bad} -> {[d.rule for d in diags]}",
                )

        # Clean prose + protected code/URL/eコマース passes with 0 diagnostics
        clean = (
            "PHP エラーログ、1時間、PR #%dの状態、eコマース (1〜10件)。"
            "<code>PHPコード（例）</code> https://example.com/a,b"
        )
        self.assertEqual(self._single_entry_diags("Source #%d <code>x</code>", clean), [])

        # Comma-separated keyword lists keep ASCII commas without W02_ASCII_PUNCT false positives
        kw_comment = "translators: Comma-separated words people search with to find this screen."
        self.assertEqual(
            self._single_entry_diags(
                "home, overview, activity",
                "ホーム, 概要, アクティビティ",
                comment=kw_comment,
            ),
            [],
        )
        # Normal prose commas and ASCII periods inside comma lists are still flagged
        self.assertTrue(
            any(
                d.rule == "W02_ASCII_PUNCT"
                for d in self._single_entry_diags("Home, overview", "ホーム, 概要")
            )
        )
        self.assertTrue(
            any(
                d.rule == "W02_ASCII_PUNCT"
                for d in self._single_entry_diags(
                    "home, overview", "ホーム, 概要.", comment=kw_comment
                )
            )
        )

    def test_tier0_normalizer_protects_code_and_fixes_prose(self):
        raw = "  範囲 1～10　件 <code>a～b　</code> を保存しました 。 "
        norm = normalize_translation("Save range.", raw)
        self.assertEqual(norm, "範囲 1〜10 件 <code>a～b　</code> を保存しました。")

    def test_cross_file_drift_and_tier3_review_rules(self):
        p1 = Path("wp-plugins-x-stable-ja.po")
        p2 = Path("wp-plugins-x-stable-readme-ja.po")
        d1 = parse_po(SAMPLE_HEADER + '\nmsgid "API Token"\nmsgstr "API トークン"\n')
        d2 = parse_po(SAMPLE_HEADER + '\nmsgid "API Token"\nmsgstr "API キー"\n')
        diags = lint_documents([(p1, d1), (p2, d2)])
        self.assertTrue(any(d.rule == "W05_CROSS_FILE_DRIFT" for d in diags))

        cl = self._single_entry_diags(
            "Fixes bug", "バグを修正しました。", comment="Found in changelog list item."
        )
        self.assertTrue(any(d.rule == "R02_CHANGELOG_STYLE" for d in cl))
        faq = self._single_entry_diags(
            "Does it work?", "動作しますか。", comment="Found in faq header."
        )
        self.assertTrue(any(d.rule == "R03_FAQ_HEADER" for d in faq))


class GlotPressAndCLIEndToEndTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            code = cli_main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_slug_resolution_and_stats_html_parsing(self):
        self.assertEqual(
            resolve_slug("https://ja.wordpress.org/plugins/two-factor/").slug,
            "two-factor",
        )
        self.assertFalse(
            resolve_slug("https://translate.wordpress.org/locale/ja/default/wp-plugins/two-factor/").inferred
        )
        inferred = resolve_slug("Two Factor")
        self.assertEqual(inferred.slug, "two-factor")
        self.assertTrue(inferred.inferred)

        html = """
        <table>
          <tr>
            <td class="set-name"><a href="/projects/wp-plugins/two-factor/stable/ja/default/">Stable (latest release)</a> 95%</td>
            <td class="stats translated">190</td>
            <td class="stats fuzzy">2</td>
            <td class="stats untranslated">8</td>
            <td class="stats waiting">0</td>
            <td class="stats changesrequested">—</td>
          </tr>
        </table>
        """
        rows = parse_statistics_html(html, "two-factor", "ja", "default")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["project"], "stable")
        self.assertEqual(rows[0]["percent"], 95.0)
        self.assertEqual(rows[0]["untranslated"], 8)
        self.assertIsNone(rows[0]["changesrequested"])

    def test_end_to_end_deduplicated_batch_apply_review_and_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            po_dir = root / "po"
            po_dir.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Tester"], check=True)

            stable_po = po_dir / "wp-plugins-demo-stable-ja.po"
            readme_po = po_dir / "wp-plugins-demo-stable-readme-ja.po"

            # "Save settings" appears in BOTH stable and readme!
            stable_po.write_text(
                SAMPLE_HEADER
                + '\n#, gp-priority: high\nmsgid "Save settings"\nmsgstr ""\n'
                + '\nmsgid "Select browser"\nmsgstr ""\n',
                encoding="utf-8",
            )
            readme_po.write_text(
                SAMPLE_HEADER
                + '\nmsgid "Save settings"\nmsgstr ""\n'
                + '\n#. Found in changelog list item.\nmsgid "Fixes compatibility"\nmsgstr ""\n',
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "demo の PO を取得"], check=True)

            # 1. `wpja batch` deduplicates "Save settings" across both files into 3 unique items
            batch_file = root / "batch.json"
            code, _, err = self._run_cli(
                ["batch", "--slug", "demo", "--po-dir", str(po_dir), "-o", str(batch_file)]
            )
            self.assertEqual(code, 0, err)
            packet = json.loads(batch_file.read_text(encoding="utf-8"))
            self.assertEqual(packet["count"], 3)
            save_id = compute_entry_id("", "Save settings", "")
            browser_id = compute_entry_id("", "Select browser", "")
            fix_id = compute_entry_id("", "Fixes compatibility", "")

            save_rec = next(e for e in packet["entries"] if e["id"] == save_id)
            self.assertEqual(len(save_rec["targets"]), 2)
            browser_rec = next(e for e in packet["entries"] if e["id"] == browser_id)
            self.assertEqual(browser_rec["glossary"]["browser"], "ブラウザー")

            # 2. `wpja apply` blocks broken fullwidth input via Write-time Lint Gate
            bad_ans = root / "bad.json"
            bad_ans.write_text(
                json.dumps({save_id: "設定を保存！"}), encoding="utf-8"
            )
            code, _, err = self._run_cli(
                ["apply", "--slug", "demo", "--po-dir", str(po_dir), str(bad_ans)]
            )
            self.assertEqual(code, 1)
            self.assertIn("E04_FULLWIDTH", err)

            # 3. `wpja apply` writes valid translations simultaneously to BOTH stable & readme
            good_ans = root / "good.json"
            good_ans.write_text(
                json.dumps(
                    {
                        save_id: "設定を保存",
                        browser_id: "ブラウザーを選択",
                        fix_id: "互換性を修正",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            code, out, err = self._run_cli(
                ["apply", "--slug", "demo", "--po-dir", str(po_dir), str(good_ans), "--normalize"]
            )
            self.assertEqual(code, 0, err)

            # 4. `wpja review --aspect ui` & `wpja audit` pass cleanly
            code, rev_out, _ = self._run_cli(
                ["review", "--slug", "demo", "--po-dir", str(po_dir), "--aspect", "ui", "--json"]
            )
            self.assertEqual(code, 0)
            self.assertGreaterEqual(json.loads(rev_out)["total"], 2)

            code, aud_out, _ = self._run_cli(
                ["audit", "--slug", "demo", "--po-dir", str(po_dir), "--json"]
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(aud_out)["total"], 0)

            # 5. `wpja finish --commit` validates msgfmt + HEAD invariance + commits ONLY POs
            # Leave an untracked scratch file in root to verify `--only` commit isolation
            (root / "untracked.txt").write_text("do not commit", encoding="utf-8")
            code, fin_out, err = self._run_cli(
                ["finish", "--slug", "demo", "--po-dir", str(po_dir), "--commit", "--json"]
            )
            self.assertEqual(code, 0, err)
            fin_data = json.loads(fin_out)
            self.assertTrue(fin_data["ok"])
            self.assertTrue(fin_data["commit"])
            self.assertEqual(len(fin_data["markdown_links"]), 2)


if __name__ == "__main__":
    unittest.main()
