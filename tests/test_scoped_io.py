"""The fast path must preserve confinement, accounting and the original deadline."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import Body, BodyError, LEDGER
from shengsheng.kernel import split_pending


class ScopedIOTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.body = Body(self.root / "body")

    def read(self, name):
        return self.body.read(name, "sandbox", scoped=True)

    def test_one_metered_read_per_file_and_no_phantom_reads(self):
        self.body.write("data/input", b"one", "kernel")
        self.assertEqual(self.read("data/input"), b"one")
        self.assertIsNone(self.read("data/absent"))
        self.assertIsNone(self.read("data"))
        rows = self.body.ledger_rows()
        self.assertEqual([(r["seq"], r["actor"], r["op"], r["bytes"]) for r in rows],
                         [(1, "kernel", "write", 3), (2, "sandbox", "read", 3)])
        again = Body(self.body.root)
        again.read("data/input", "kernel")
        self.assertEqual(again.ledger_rows()[-1]["seq"], 3)

    def test_scoped_reader_rechecks_links_aliases_and_private_files(self):
        self.body.write("data/input", b"readable", "kernel")
        self.assertEqual(self.read("data/input"), b"readable")
        link = self.body.root / "data/input"
        link.unlink()
        for target in (self.root / "outside", self.body.root / "data/second"):
            target.write_bytes(b"not intended")
            link.symlink_to(target)
            with self.assertRaises(BodyError):
                self.read("data/input")
            link.unlink()
        for name in ("data//second", "data/./second", "calls/request", "desk/relationship/a", "blobs/d",
                     "data/../index/n", str(self.body.root / "data/second")):
            with self.subTest(name=name), self.assertRaises(BodyError):
                self.read(name)

    def test_ledger_cannot_be_redirected_after_open(self):
        self.body.meter("kernel", "read", "sample", 0)
        ledger = self.body.root / LEDGER
        target = self.root / "other"
        ledger.rename(target)
        ledger.symlink_to(target)
        with self.assertRaises(BodyError):
            self.body.meter("kernel", "read", "sample", 1)
        self.assertEqual(json.loads(target.read_text())["seq"], 1)

    def test_pending_keeps_both_limits_and_all_unread_suffixes(self):
        first = {"text": "甲乙丙", "offset": 5}
        pending = [first, {"kind": "timer"}] + [{"text": "丁"}] * 31
        head, tail = split_pending(pending, 2)
        self.assertEqual(head, [{"text":"甲乙", "offset":5, "continues":True}])
        self.assertEqual(tail, [{"text":"丙", "offset":7}, *pending[1:]])
        self.assertEqual(split_pending(pending, 3), (pending[:2], pending[2:]))
        self.assertEqual(split_pending(pending, 80), (pending[:32], pending[32:]))
