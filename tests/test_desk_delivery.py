"""A native desk turn is a bounded SSE envelope with an explicit final frame."""
from http.client import HTTPConnection
import json
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from shengsheng.desk import make_server
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel


class LocalDeliveryTest(unittest.TestCase):
    def test_only_complete_turns_advertise_buffered_delivery(self):
        kernel = Kernel(self.enterContext(TemporaryDirectory()), EchoModel())
        kernel.init()
        server = self.enterContext(make_server(kernel))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def post(op, **fields):
            connection = HTTPConnection(*server.server_address, timeout=10)
            self.addCleanup(connection.close)
            body = dict(op=op, projectId="proj-default", owner="isolated", **fields)
            connection.request("POST", "/environment/desk", json.dumps(body).encode(),
                               {"Authorization": "Bearer " + server.token})
            response = connection.getresponse()
            data = response.read()
            self.assertEqual(int(response.getheader("Content-Length")), len(data))
            return response.status, response.headers.get_all("X-Shengsheng-Delivery"), data

        status, marker, raw = post("state")
        self.assertEqual((status, marker), (200, None))
        state = json.loads(raw)
        self.assertEqual(post("turn", mindId=state["mindId"], version=state["version"])[:2], (400, None))
        self.assertEqual(post("turn", mindId="stale", version=state["version"])[:2], (409, None))
        status, marker, data = post("turn", mindId=state["mindId"], version=state["version"],
                                    requestId="one", sessionId="first", sources={}, user="早安")
        self.assertEqual((status, marker), (200, ["complete-v1"]))
        frames = [json.loads(row[5:]) for row in data.splitlines() if row.startswith(b"data:")]
        self.assertEqual([e["type"] for e in frames], ["content_delta", "done"])
        self.assertEqual(frames[0]["delta"], frames[1]["payload"]["content"])
        self.assertEqual(kernel.model.calls, 1)
