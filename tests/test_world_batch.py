"""Meter each source once, including when the same field changes twice in a batch."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from shengsheng import kernel


class WorldBatch(unittest.TestCase):
    def test_single_read_exchange_for_short_input(self):
        with TemporaryDirectory() as td:
            k=kernel.Kernel(Path(td),None,evolve=True)
            k.init()
            original=kernel.run_signal_script
            requests=[]

            def capture(code, signal, state, read_fn, **kw):
                def observe(*paths):
                    requests.append(paths)
                    return read_fn(*paths)
                return original(code,signal,state,observe,**kw)

            with patch.object(kernel,"run_signal_script",capture):
                k.observe("feedback",dict(kind="edit",author_id="new",
                    facts=[dict(entity="card",attribute="tag",value=value) for value in ("blue","grey","blue")]),"work")
            self.assertEqual(requests, [("index/work/world.json","index/work/facts/new/edit.json","index/work/facts/card/tag.json")])
            record=k.body.read_json("index/work/facts/card/tag.json","kernel")
            self.assertEqual((record["version"],record["value"],record["superseded"]["value"]),(3,"blue","grey"))

    def test_oversize_batch_does_not_exceed_the_read_bound(self):
        with TemporaryDirectory() as td:
            k=kernel.Kernel(Path(td),None,evolve=True)
            k.init()
            for n in (0,1):
                rows=[dict(entity="case",attribute=f"t{i}",value=f"{n}-{i}") for i in range(8)]
                k.observe("feedback",dict(kind="edit",facts=rows),"work")
            for i in range(8):
                row=k.body.read_json(f"index/work/facts/case/t{i}.json","kernel")
                self.assertEqual((row["version"],row["value"]),(2,f"1-{i}"))
            self.assertEqual(len(k.body.read_json("index/work/world.json","kernel")["facts"]),9)
