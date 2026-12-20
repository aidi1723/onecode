"""Versioned syntax summaries preserve interfaces without executing source."""
from __future__ import annotations

import ast
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.semantic_summary import format_summaries, summarize_source


class SemanticSummaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_complete_python_signature_and_nested_qualifications(self):
        source = '''@decorator(factory(1))
class Service(Base[T], metaclass=Meta):
    @classmethod
    async def fetch(cls, key: str, /, count: int = 2, *args: bytes, strict: bool = True,
                    mode=None, **kwargs: object) -> list[str]:
        def helper(value: int = 1):
            return value
        return []
'''
        self.write("service.py", source)
        summary = summarize_source(self.root, "service.py")
        self.assertEqual(summary.status, "ok")
        self.assertEqual(summary.content_sha256, hashlib.sha256(source.encode()).hexdigest())
        self.assertEqual(summary.coverage, "python_syntax_signatures")
        entries = {entry.qualified_name: entry for entry in summary.signatures}
        self.assertEqual(set(entries), {"Service", "Service.fetch", "Service.fetch.helper"})
        cls = entries["Service"]
        self.assertEqual(cls.decorators, ("decorator(factory(1))",))
        self.assertIn("metaclass=Meta", cls.signature)
        method = entries["Service.fetch"]
        self.assertEqual(method.decorators, ("classmethod",))
        self.assertEqual(method.start_line, 3)
        self.assertEqual(method.end_line, 8)
        # Reparse the generated interface: every argument category and annotation survives.
        node = ast.parse(method.signature + "\n    pass").body[0]
        self.assertIsInstance(node, ast.AsyncFunctionDef)
        self.assertEqual([arg.arg for arg in node.args.posonlyargs], ["cls", "key"])
        self.assertEqual(node.args.vararg.arg, "args")
        self.assertEqual(node.args.kwarg.arg, "kwargs")
        self.assertEqual([arg.arg for arg in node.args.kwonlyargs], ["strict", "mode"])
        original = ast.parse(source).body[0].body[0]
        self.assertEqual(ast.dump(node.args), ast.dump(original.args))
        self.assertEqual(ast.dump(node.returns), ast.dump(original.returns))

    def test_required_keyword_only_separator_is_preserved(self):
        self.write("kw.py", "def f(a=1, *, b: str, c=None) -> None:\n    pass\n")
        result = summarize_source(self.root, "kw.py")
        self.assertEqual(result.signatures[0].signature, "def f(a=1, *, b: str, c=None) -> None:")

    def test_default_annotation_and_decorator_expressions_are_never_evaluated(self):
        marker = self.root / "executed"
        text = f'''@open({str(marker)!r}, "w").write("decorator")
def f(x: open({str(marker)!r}, "w") = open({str(marker)!r}, "w")):
    pass
'''
        self.write("danger.py", text)
        result = summarize_source(self.root, "danger.py")
        self.assertEqual(result.status, "ok")
        self.assertFalse(marker.exists())
        self.assertIn("open(", result.signatures[0].signature)

    def test_content_change_with_unchanged_mtime_updates_hash_and_signature(self):
        path = self.write("same.py", "def first(a):\n    pass\n")
        original = path.stat()
        before = summarize_source(self.root, "same.py")
        path.write_text("def other(b):\n    pass\n", encoding="utf-8")
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        after = summarize_source(self.root, "same.py")
        self.assertNotEqual(before.content_sha256, after.content_sha256)
        self.assertEqual(after.signatures[0].qualified_name, "other")

    def test_hash_and_parse_use_the_same_bytes_snapshot(self):
        path = self.write("race.py", "def before(a):\n    pass\n")
        before = path.read_bytes()
        real_parse = ast.parse

        def change_after_snapshot(source, *args, **kwargs):
            path.write_text("def after(b):\n    pass\n", encoding="utf-8")
            return real_parse(source, *args, **kwargs)

        with patch("onecode.kernel.semantic_summary.ast.parse", side_effect=change_after_snapshot):
            summary = summarize_source(self.root, "race.py")
        self.assertEqual(summary.content_sha256, hashlib.sha256(before).hexdigest())
        self.assertEqual(summary.signatures[0].qualified_name, "before")

    def test_syntax_error_and_unsupported_language_are_explicit_unknown(self):
        self.write("bad.py", "def broken(:\n")
        self.write("thing.ts", "export function f(x: string): number { return 1; }\n")
        bad = summarize_source(self.root, "bad.py")
        unsupported = summarize_source(self.root, "thing.ts")
        self.assertEqual(bad.status, "syntax_error")
        self.assertEqual(unsupported.status, "unsupported_language")
        self.assertEqual(bad.coverage, "unknown")
        self.assertEqual(unsupported.signatures, ())
        rendered = format_summaries([bad, unsupported], max_chars=2000)
        self.assertIn("syntax_error", rendered)
        self.assertIn("unsupported_language", rendered)
        self.assertIn("read_file", rendered)

    def test_source_encoding_cookie_supported(self):
        raw = '# coding: latin-1\ndef café(a="é"):\n    pass\n'.encode("latin-1")
        (self.root / "encoded.py").write_bytes(raw)
        summary = summarize_source(self.root, "encoded.py")
        self.assertEqual(summary.status, "ok")
        self.assertEqual(summary.content_sha256, hashlib.sha256(raw).hexdigest())
        self.assertEqual(summary.signatures[0].qualified_name, "café")

    def test_unreadable_secret_traversal_and_external_symlink_never_expose_source(self):
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "_outside.py")
        outside.write_text("def secret():\n    pass\n", encoding="utf-8")
        self.addCleanup(outside.unlink, missing_ok=True)
        (self.root / "alias.py").symlink_to(outside)
        self.write(".env", "TOKEN=secret\n")
        for path in ("missing.py", ".env", "../" + outside.name, "alias.py", str(outside)):
            with self.subTest(path=path):
                result = summarize_source(self.root, path)
                self.assertEqual(result.status, "unreadable")
                self.assertIsNone(result.content_sha256)
                self.assertEqual(result.signatures, ())
                self.assertNotIn("def secret", format_summaries([result], max_chars=1500))

    def test_formatter_is_bounded_and_never_silently_clips_a_signature(self):
        self.write("many.py", "\n".join(f"def f{i}(value: int = {i}) -> int:\n    return value" for i in range(40)))
        summary = summarize_source(self.root, "many.py")
        rendered = format_summaries([summary], max_chars=900)
        self.assertLessEqual(len(rendered), 900)
        self.assertIn("truncated", rendered)
        self.assertIn(summary.content_sha256, rendered)
        for line in rendered.splitlines():
            if line.startswith("  L"):
                self.assertTrue(line.endswith(":"), line)
        self.assertEqual(format_summaries([summary], max_chars=0), "")
        with self.assertRaises(ValueError):
            format_summaries([summary], max_chars=-1)

    def test_large_files_have_bounded_read_with_no_partial_hash_claim(self):
        self.write("large.py", "#" * 1000)
        summary = summarize_source(self.root, "large.py", max_source_bytes=100)
        self.assertEqual(summary.status, "too_large")
        self.assertIsNone(summary.content_sha256)
        self.assertEqual(summary.coverage, "unknown")

    def test_empty_python_has_known_empty_signature_coverage(self):
        self.write("empty.py", "# module marker\n")
        summary = summarize_source(self.root, "empty.py")
        self.assertEqual(summary.status, "ok")
        self.assertEqual(summary.signatures, ())
        rendered = format_summaries([summary], max_chars=1000)
        self.assertIn("0 signatures", rendered)
        self.assertIn("not patch text", rendered)


if __name__ == "__main__":
    unittest.main()
