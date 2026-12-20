"""只读归档目录、时间与批次索引回归。"""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from datahub.archive_index import build_evidence_index, evidence_lines, index_status
from tools.index_traffic_archive import main


class TrafficArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.index = self.root / "cache"
        self.source = self.root / "server.log"
        self.env = patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=tmp.name,
                              AITC_ARCHIVE_INDEX_DIR=str(self.index))
        self.env.start()
        self.addCleanup(self.env.stop)
        with self.source.open("w") as f:
            for road, batch, stamp in [
                ("22", "outside", 200), ("11", "first", 150), ("11", "basis", 201),
                ("11", "first", 242), ("11", "later", 250), ("11", "basis", 260),
                ("11", "unknown", "2026-12-09T00:00:00"),
            ]:
                print("INFO", json.dumps(dict(event="aitc.decision", intersection_id=road,
                      batch_id=batch, input_timestamp=stamp, note="PRIVATE")), file=f)
            print("non-event", file=f)
            f.write('{"event":"aitc.decision",')

    def test_time_lookup_preserves_repeated_linked_and_uncertain_rows(self):
        build_evidence_index(self.source, self.index, "trace")
        rows = evidence_lines(self.source, "trace", "11", window=(200, 250), linked={"first"})
        self.assertEqual([n for n, _ in rows], [2, 3, 4, 6, 7, 9])
        rows = evidence_lines(self.source, "trace", "11", batch="first")
        self.assertEqual([n for n, _ in rows], [2, 4, 9])
        self.assertIsNone(evidence_lines(self.source, "shadow", "11"))
        db, = self.index.iterdir()
        self.assertNotIn(b"PRIVATE", db.read_bytes())
        db.write_bytes(b"corrupt")
        self.assertIsNone(evidence_lines(self.source, "trace", "11"))
        self.assertEqual(index_status(self.source, "trace")["state"], "index_unavailable")

    def test_catalog_never_builds_or_silently_uses_stale_index(self):
        day = ["--start", "2026-11-25"]
        (self.root / "2026-11-25_extend.txt").touch()

        def catalog():
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(day + ["--status"]), 0)
            return {r["kind"]: r for r in json.loads(out.getvalue())["files"]}

        before = catalog()
        self.assertFalse(self.index.exists())
        self.assertEqual(before["trace"]["state"], "unindexed")
        self.assertEqual(before["extend"]["state"], "file_only")
        self.assertEqual(before["queue"]["state"], "source_missing")
        with redirect_stdout(StringIO()):
            self.assertEqual(main(day + ["--kinds", "trace"]), 0)
        row = catalog()["trace"]
        self.assertEqual((row["state"], row["positions"], row["unassigned"]), ("indexed", 8, 1))
        with self.source.open("ab") as f:
            f.write(b"\n")
        self.assertEqual(catalog()["trace"]["state"], "stale")
        self.assertIsNone(evidence_lines(self.source, "trace", "11"))
