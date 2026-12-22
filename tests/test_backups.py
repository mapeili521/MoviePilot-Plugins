import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v3/localnforefresh"))
from backups import location, maintain


class Retention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def batch(self, number, days, size=5):
        folder = self.root / f"{number:032x}"
        folder.mkdir()
        key = "b" * 32
        (folder / (key + ".bak")).write_bytes(b"x" * size)
        (folder / (key + ".json")).write_text(json.dumps(
            dict(path="/media/A.nfo", after="a" * 64, existed=True)))
        stamp = time.time() - days * 86400
        os.utime(folder, (stamp, stamp))
        return folder

    def test_age_stats_and_protection(self):
        old = self.batch(1, 12)
        latest = self.batch(2, 9)
        maintain(self.root, {}, latest.name, False)
        self.assertTrue(old.exists())
        maintain(self.root, {}, latest.name, True)
        self.assertFalse(old.exists())
        self.assertTrue(latest.exists())

    def test_count(self):
        old = self.batch(1, 3)
        self.batch(2, 2)
        self.batch(3, 1)
        maintain(self.root, {"keep_batches":2}, None, True)
        self.assertFalse(old.exists())
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_size_and_unknown(self):
        old = self.batch(1, 2, 1100000)
        latest = self.batch(2, 1, 1200000)
        unknown = self.batch(3, 10)
        (unknown / "notes").touch()
        link = self.root / ("f" * 32)
        link.symlink_to(latest)
        maintain(self.root, {"keep_mb":1}, None, True)
        self.assertFalse(old.exists())
        self.assertTrue(latest.exists() and link.is_symlink() and (unknown / "notes").exists())

    def test_custom_and_invalid(self):
        self.assertEqual(location(self.root, str(self.root), "demo"), self.root / "LocalNfoRefresh-demo")
        with self.assertRaises(ValueError):
            location(self.root, "relative", "demo")
        old = self.batch(1, 12)
        with self.assertRaises(ValueError):
            maintain(self.root, {"keep_days":-1}, None, True)
        self.assertTrue(old.exists())
