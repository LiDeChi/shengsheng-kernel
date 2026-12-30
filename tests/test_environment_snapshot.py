"""The author reads a single current version and rechecks all targets on each invocation."""
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import unittest

from shengsheng import kernel
from shengsheng.body import BodyError
from shengsheng.sandbox import SandboxFault
from tests.test_selection_scope import environment


class AuthorVersionCheck(unittest.TestCase):
    root = "data/authors/solo/"
    paths = ("env/diffs/v0001-v0002.json", "env/v0002.json")

    def setUp(self):
        self.k = kernel.Kernel(self.enterContext(TemporaryDirectory()), None, evolve=True)
        self.k.init()
        self.body = self.k.body
        self.body.write_json(self.root+"profile.json", {"author_id":"solo"}, "kernel")
        self.body.write_json(self.root+"research.json", {"call":"000001"}, "kernel")
        prior = dict(environment("a"), version="v0001", author_id="solo",
                     decision={"kind":"local_author"}, pinned_artifacts=[dict(kind="agent_result")])
        self.body.write_json(self.root+"env/v0001.json", prior, "kernel")
        self.request = dict(phase="evolve",author_id="solo",inputs=dict(local_author=True, head="v0001"))
        self.response = dict(self.request,answer=dict(reason="next",env=environment("b")),call="000009")

    def execute(self, arg):
        return self.k._local("data/habitat/author.js",arg)

    def test_version_and_both_targets_share_one_roundtrip_without_fake_reads(self):
        run, batches = kernel.run_signal_script, []
        def observe(code, signal, state, reader, **kwargs):
            def read(*keys):
                batches.append(keys)
                return reader(*keys)
            return run(code,signal,state,read,**kwargs)
        with patch.object(kernel, "run_signal_script", observe):
            result = self.execute(self.response)
        self.assertEqual(len(batches), 1)
        self.assertCountEqual(batches[0], [self.root+p for p in ("profile.json","research.json","env/v0001.json",*self.paths)])
        rows = [r["path"] for r in self.body.ledger_rows() if r["actor"]=="sandbox" and r["op"]=="read"]
        self.assertCountEqual(rows, [self.root+p for p in ("profile.json","research.json","env/v0001.json")])
        self.assertEqual(set(result["writes"]), {self.root+p for p in self.paths})
        self.assertEqual(json.loads(result["writes"][self.root+self.paths[-1]])["version"], "v0002")

    def test_replacement_between_dispatch_and_commit_is_never_accepted(self):
        for path in self.paths:
            with self.subTest(path=path):
                self.assertIn("prompt",self.execute(self.request))
                key = self.root+path
                self.body.write(key,b"", "kernel")
                with self.assertRaisesRegex(SandboxFault,"already committed"):
                    self.execute(self.response)
                self.assertEqual(self.body.read(key,"kernel"),b"")
                self.body.path(key).unlink()

    def test_existing_directory_empty_file_and_replaced_ancestor_are_distinct(self):
        path = self.root+"env"
        self.assertFalse(self.body.exists(path))
        self.assertIsNone(self.body.read(path,"sandbox",scoped=True))
        self.body.write(self.root+"empty",b"", "kernel")
        self.assertEqual(self.body.read(self.root+"empty","sandbox",scoped=True),b"")
        folder = self.body.path(path)
        target = folder.rename(folder.with_name("other"))
        folder.symlink_to(target,target_is_directory=True)
        for key in (path,path+"/v0001.json",path+"/absent"):
            with self.subTest(key=key), self.assertRaises(BodyError):
                self.body.read(key,"sandbox",scoped=True)
