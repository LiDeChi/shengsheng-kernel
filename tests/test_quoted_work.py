import asyncio
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from bridges.codex import CodexModel
from bridges.listener import quoted_work
from bridges.desk_protocol import RelationshipError
from shengsheng.desk import Desk
from shengsheng.kernel import Kernel


class QuotedWork(unittest.TestCase):
    def test_explicit_scope_and_stop(self):
        with TemporaryDirectory() as tmp:
            k=Kernel(tmp,CodexModel())
            k.init()
            desk=Desk(k)
            channels=desk.state("proj-default")["rules"]
            row=dict(kind="quoted_work",id="sheet",work_id="sheet",author_id="a",work_version="v1",
                     manifest_sha256="a"*64,title="纸景",question="哪一折？",left_to_right=["巢","船"])
            question="【作品引用 sheet "+row["manifest_sha256"]+"】\n【用户提问】\n这里呢？"
            sources=dict(component=[row],interactions=[],workspace=[])
            started=Event()
            async def wait(*args,**kwargs):
                started.set()
                await asyncio.sleep(30)
            def ask(user):
                with k.lock:
                    quoted_work(k,user,sources,channels,dict(kind="desk_turn"))
            with patch.object(CodexModel,"run",wait), ThreadPoolExecutor(1) as pool:
                ask("这里呢？")
                channels["component"]["capture"]="off"
                ask(question)
                self.assertFalse(started.is_set())
                channels["component"]["capture"]="on"
                pending=pool.submit(ask,question)
                self.assertTrue(started.wait(3))
                with k.lock:
                    k.preempt()
                with self.assertRaises(RelationshipError) as exc:
                    pending.result(timeout=3)
                self.assertEqual(exc.exception.status,499)
                self.assertNotIn("listener",row)
