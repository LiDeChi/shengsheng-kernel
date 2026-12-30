"""Never follow an alias when reading an experience, writing a result or appending costs."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import Body, BodyError, LEDGER


class Aliases(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.b = Body(self.temp / "body")
        self.b.write("data/open", b"ok", "designer")

    def test_reject_non_directories_and_ambiguous_names_before_opening(self):
        for rel in ("data/open/child", "data/./open", "data//open", "data/open\x00.tmp", "data/open/"):
            with self.subTest(rel=rel), self.assertRaises(BodyError):
                self.b.read(rel, "sandbox", scoped=True)
        self.assertEqual(self.b.read("data/open", "sandbox", scoped=True), b"ok")
        self.assertIsNone(self.b.read("data/absent/subitem", "sandbox", scoped=True))

    def test_readers_reject_a_hard_link_into_another_project(self):
        other = self.b.root / "data/projects/other/example"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"not in scope")
        (self.b.root / "data/link").hardlink_to(other)
        with self.assertRaises(BodyError):
            self.b.read("data/link", "sandbox", scoped=True)
        with self.assertRaises(BodyError):
            self.b.read("data/link", "assembler")
        self.assertEqual(other.read_bytes(), b"not in scope")

    def test_ledger_and_local_output_do_not_follow_new_aliases(self):
        target = self.temp / "other-ledger"
        target.hardlink_to(self.b.root / LEDGER)
        before = target.read_bytes()
        with self.assertRaises(BodyError):
            self.b.meter("mind", "model", "example", 0)
        self.assertEqual(target.read_bytes(), before)
        with self.assertRaises(BodyError):
            Body(self.b.root)

    def test_destination_links_and_replaced_root_are_rejected(self):
        path = self.b.root / "data"
        (path / "alias").symlink_to(path / "open")
        with self.assertRaises(BodyError):
            self.b.write("data/alias", b"changed", "mind")
        self.assertEqual((path / "open").read_bytes(), b"ok")
        self.b.root.rename(self.temp / "old")
        self.b.root.mkdir()
        (self.b.root / "data").mkdir()
        (self.b.root / "data/open").write_bytes(b"unrelated")
        with self.assertRaises(BodyError):
            self.b.read("data/open", "mind", scoped=True)
