"""归档索引只负责定位，缺失、损坏、过期时仍按原文查证。"""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from datahub import flow_index
from datahub.archive import read_rows
from datahub.archive_index import index_status
from datahub.flow_index import build_index, indexed_lines
from tools.index_flow_archive import main


class FlowArchiveIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.source = root / "2026-12-08_flow.txt"
        self.directory = root / "测试 #1"
        settings = patch.dict(
            os.environ, AITC_FLOW_INDEX_DIR=str(self.directory), AITC_DIAGNOSTIC_LOG_DIR=str(root)
        )
        settings.start()
        self.addCleanup(settings.stop)
        self.identifier = "a" * 32
        row = json.dumps({"ts": 300, "AITC_FLOW_ID": self.identifier, "plate": "SECRET_PLATE"})
        self.source.write_bytes(
            (row + '\r\n\n{"ts":"200","AITC_FLOW_ID":"SECRET_ID"}\n' + row + '\n{"ts":400}').encode()
        )

    def rows(self, lookup):
        audit = {}
        lines = indexed_lines(self.source, lookup)
        result = list(read_rows(self.source, audit, lines=lines))
        return [n for n, row in result], audit[str(self.source)]["state"]

    def test_preserves_physical_order_line_numbers_duplicate_ids_and_privacy(self):
        self.assertEqual(build_index(self.source, self.directory), 4)
        for query, expected in [
            ((200, 400), [1, 3, 4]), (self.identifier, [1, 4]), (2, []), (3, [3]), ((1, 200), [])
        ]:
            with self.subTest(query=query):
                result = indexed_lines(self.source, query)
                self.assertIsNotNone(result)
                self.assertEqual([n for n, line in result], expected)
        db, = self.directory.iterdir()
        self.assertNotIn(b"SECRET", db.read_bytes())

    def test_query_never_creates_index_or_uses_it_without_the_source(self):
        self.assertIsNone(indexed_lines(self.source, 1))
        self.assertFalse(self.directory.exists())
        build_index(self.source, self.directory)
        self.source.rename(self.source.with_suffix(".moved"))
        self.assertEqual(self.rows(1), ([], "file_missing"))

    def test_missing_sqlite_support_does_not_disable_queries(self):
        build_index(self.source, self.directory)
        with patch.dict(sys.modules, {"sqlite3": None}):
            self.assertEqual(index_status(self.source, "flow")["state"], "sqlite_unavailable")
            self.assertIsNone(indexed_lines(self.source, 1))
            self.assertEqual(self.rows(1), ([1, 3, 4, 5], "read_ok"))

    def test_append_and_same_size_replacement_invalidate_even_an_empty_result(self):
        build_index(self.source, self.directory)
        self.assertEqual(indexed_lines(self.source, (500, 501)), [])
        with self.source.open("ab") as stream:
            stream.write(b'\n{"ts":500}\n')
        self.assertIsNone(indexed_lines(self.source, (500, 501)))
        build_index(self.source, self.directory)
        replacement = self.source.with_suffix(".new")
        replacement.write_bytes(self.source.read_bytes().replace(b"500", b"501"))
        old = self.source.stat()
        os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
        os.replace(replacement, self.source)
        self.assertIsNone(indexed_lines(self.source, (501, 502)))
        build_index(self.source, self.directory)
        self.assertEqual(self.rows((501, 502)), ([6], "read_ok"))

    def test_malformed_record_cannot_be_hidden_or_replace_published_index(self):
        build_index(self.source, self.directory)
        db, = self.directory.iterdir()
        previous = db.read_bytes()
        with self.source.open("ab") as stream:
            stream.write(b'\n{broken\n')
        with self.assertRaisesRegex(ValueError, "第 6 行"):
            build_index(self.source, self.directory)
        self.assertEqual(db.read_bytes(), previous)
        self.assertEqual(self.rows((999, 1000)), ([1, 3, 4, 5], "parse_failed"))
        for bad in (b'{}', b'null', b'{"ts":1e100}', b'{"ts":null}'):
            self.source.write_bytes(bad)
            with self.assertRaises(ValueError):
                build_index(self.source, self.directory)

    def test_source_changed_during_build_is_not_published(self):
        original = flow_index._positions

        def changing(stream):
            yield from original(stream)
            with self.source.open("ab") as out:
                out.write(b'\n{"ts":500}')

        with patch.object(flow_index, "_positions", changing):
            with self.assertRaisesRegex(ValueError, "原文件发生变化"):
                build_index(self.source, self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_lookup_budget_or_broken_db_falls_back_without_partial_result(self):
        build_index(self.source, self.directory)
        for name in ("MAX_HITS", "MAX_BYTES"):
            with patch.object(flow_index, name, 1):
                self.assertIsNone(indexed_lines(self.source, (200, 400)))
                self.assertEqual(self.rows((200, 400)), ([1, 3, 4, 5], "read_ok"))
        db, = self.directory.iterdir()
        db.write_bytes(b"broken")
        self.assertIsNone(indexed_lines(self.source, (200, 400)))
        self.assertEqual(db.read_bytes(), b"broken")

    def test_command_reports_missing_day_but_indexes_available_archive(self):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--start", "2026-12-07", "--end", "2026-12-08"]), 1)
            self.assertEqual(main(["--start", "2026-12-08"]), 0)
        self.assertIn("2026-12-07 缺少", output.getvalue())
        self.assertEqual(self.rows(3), ([3], "read_ok"))
