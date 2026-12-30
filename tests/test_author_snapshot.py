"""A batched read cannot manufacture or replace a committed author file."""
from tempfile import TemporaryDirectory
import unittest

from shengsheng.kernel import Kernel
from shengsheng.sandbox import SandboxFault


class AuthorSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.kernel = Kernel(self.enterContext(TemporaryDirectory()), None, evolve=True)
        self.kernel.init()
        self.path = "data/habitat/author.js"
        self.query = dict(phase="search", author_id="qa", inputs=dict(topic="unit", local_author=True),
                          call="000001", answer=dict(question="which", task="check"))

    def test_only_missing_files_are_open_for_creation(self):
        target = "data/authors/qa/research.json"
        self.assertIn(target, self.kernel._local(self.path, self.query)["writes"])
        for prior in (b"", b"null", b"{}"):
            self.kernel.body.write(target, prior, "kernel")
            with self.subTest(prior=prior), self.assertRaises(SandboxFault):
                self.kernel._local(self.path, self.query)
            self.assertEqual(self.kernel.body.read(target, "kernel"), prior)

    def test_each_lookup_obeys_the_commission(self):
        code = b'return {state:read("data/authors/qa/profile.json","data/authors/peer/research.json")}'
        self.kernel.body.write(self.path, code, "designer")
        with self.assertRaisesRegex(SandboxFault, "out of scope"):
            self.kernel._local(self.path, self.query)
        self.assertFalse(any("peer/" in r["path"] for r in self.kernel.body.ledger_rows()))
