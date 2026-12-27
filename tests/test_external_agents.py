"""Offline & live-capable tests for mind_harness.external_agents.

Uses real Python subprocess ACP v1 JSON-RPC 2.0 servers, real executable CLI
shims, real DualLayerHarness + Kernel + replay_all verification, and optional
live Antigravity (agy) probing when installed and authenticated.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all

from mind_harness.dual_harness import DualLayerHarness
from mind_harness.external_agents import (
    EXTERNAL_RUNS_LOG_PATH,
    AcpStdioClient,
    AgyAcpAgent,
    AgyHeadlessCliAgent,
    AntigravitySdkAgent,
    ExternalAgentAuthRequired,
    ExternalAgentCancelled,
    ExternalAgentModel,
    ExternalAgentUnavailable,
    GenericCliAgent,
    PermissionPolicy,
    find_agy_binary,
    probe_external_agents,
)
from mind_harness.schemas import assert_no_secrets, is_sha256_hex


ACP_TEST_SERVER_SCRIPT = r'''#!/usr/bin/env python3
"""Minimal faithful ACP v1 JSON-RPC 2.0 stdio test server."""
import json
import os
import sys
import threading
import time

MODE = os.environ.get("ACP_TEST_MODE", "echo")
CANCEL_EVENT = threading.Event()
PENDING_RESPONSES = {}
WRITE_LOCK = threading.Lock()
NEXT_RPC_ID = 9000


def send(obj):
    with WRITE_LOCK:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def rpc_to_client(method, params):
    global NEXT_RPC_ID
    NEXT_RPC_ID += 1
    rid = NEXT_RPC_ID
    ev = threading.Event()
    box = {}
    PENDING_RESPONSES[rid] = (ev, box)
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    ev.wait(timeout=5.0)
    PENDING_RESPONSES.pop(rid, None)
    return box


def handle_prompt(req_id, params):
    sid = params["sessionId"]
    prompt_items = params.get("prompt") or []
    text_in = " ".join(p.get("text", "") for p in prompt_items if isinstance(p, dict))

    if MODE == "auth_error":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": "Authentication required: run agy acp --login"},
        })
        return

    if MODE == "slow_cancel":
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "starting..."}},
            },
        })
        if CANCEL_EVENT.wait(timeout=10.0):
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
            return
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if MODE == "permission_probe":
        # 1. Try writing inside whitelisted path
        allowed_path = os.environ.get("ACP_ALLOWED_TARGET", "")
        denied_path = os.environ.get("ACP_DENIED_TARGET", "/etc/passwd")
        r1 = rpc_to_client(
            "session/request_permission",
            {
                "sessionId": sid,
                "toolCall": {
                    "toolCallId": "tc-allowed",
                    "title": "Write draft package",
                    "kind": "edit",
                    "locations": [{"path": allowed_path}],
                },
                "options": [
                    {"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                ],
            },
        )
        # 2. Try writing outside whitelist
        r2 = rpc_to_client(
            "session/request_permission",
            {
                "sessionId": sid,
                "toolCall": {
                    "toolCallId": "tc-escape",
                    "title": "Write outside scope",
                    "kind": "edit",
                    "locations": [{"path": denied_path}],
                },
                "options": [
                    {"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                ],
            },
        )
        # 3. Try terminal execution
        r3 = rpc_to_client(
            "session/request_permission",
            {
                "sessionId": sid,
                "toolCall": {
                    "toolCallId": "tc-term",
                    "title": "Run bash shell",
                    "kind": "execute",
                    "rawInput": {"command": "id"},
                },
                "options": [
                    {"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                ],
            },
        )
        # 4. Also verify client rejects disabled fs/write_text_file RPC
        r4 = rpc_to_client("fs/write_text_file", {"path": allowed_path, "content": "x"})
        summary = json.dumps({
            "r1": r1.get("result", {}).get("outcome", {}),
            "r2": r2.get("result", {}).get("outcome", {}),
            "r3": r3.get("result", {}).get("outcome", {}),
            "fs_err_code": r4.get("error", {}).get("code"),
        }, sort_keys=True)
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": summary}},
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if MODE == "slow_meta":
        reply = json.dumps({
            "channel_updates": {
                "environment": {"capture": "off", "delivery": "off", "weight": 0},
                "workspace": {"capture": "on", "delivery": "full", "weight": 90},
            },
            "meta_context": "# Meta-Mind Context\n- ACP Slow Mind pruned noisy environment channel.\n",
            "next_timer_s": 180,
            "expectation": {"target": "workspace", "expected_signal": "concise_workspace_answer"},
        }, ensure_ascii=False)
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "analyzing channel snr"}},
            },
        })
        for chunk in (reply[:60], reply[60:]):
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}},
                },
            })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "usage_update", "usage": {"inputTokens": 95, "outputTokens": 48}},
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    # Default echo streaming mode
    send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking..."}},
        },
    })
    send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-1",
                "title": "inspect_context",
                "kind": "read",
                "status": "completed",
                "rawInput": {"scope": "desk"},
            },
        },
    })
    reply = f"acp-ok:{len(text_in)}"
    send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply[:4]}},
        },
    })
    send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply[4:]}},
        },
    })
    send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "usage_update", "usage": {"inputTokens": 42, "outputTokens": 12}},
        },
    })
    send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})


def main():
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        if "id" in msg and "method" not in msg:
            rid = msg["id"]
            if rid in PENDING_RESPONSES:
                ev, box = PENDING_RESPONSES[rid]
                box.update(msg)
                ev.set()
            continue

        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            caps = params.get("clientCapabilities") or {}
            assert caps.get("fs", {}).get("readTextFile") is False
            assert caps.get("fs", {}).get("writeTextFile") is False
            assert caps.get("terminal") is False
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": 1,
                    "agentCapabilities": {"loadSession": False},
                    "agentInfo": {"name": "acp-test-server", "version": "1.0"},
                },
            })
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "sess-acp-001"}})
        elif method == "session/cancel":
            CANCEL_EVENT.set()
        elif method == "session/prompt":
            threading.Thread(target=handle_prompt, args=(req_id, params), daemon=True).start()


if __name__ == "__main__":
    main()
'''


FAKE_AGY_CLI_SCRIPT = r'''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("agy 1.2.0-test")
    sys.exit(0)
if os.environ.get("FAKE_AGY_AUTH_FAIL") == "1":
    sys.stderr.write("Error: Authentication required. Run agy acp --login\n")
    sys.exit(1)
prompt = ""
if "-p" in args:
    idx = args.index("-p")
    prompt = args[idx + 1] if idx + 1 < len(args) else ""
out = {
    "conversation_id": "conv-agy-7788",
    "status": "completed",
    "response": f"agy-cli-reply:{prompt[:40]}",
    "structured_output": {"ok": True, "len": len(prompt)},
    "usage": {"input_tokens": 55, "output_tokens": 19},
}
print(json.dumps(out, ensure_ascii=False))
'''


FAKE_CODEX_CLI_SCRIPT = r'''#!/usr/bin/env python3
import json
import sys

prompt = sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "thr-codex-99"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"codex-reply:{len(prompt)}"}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 64, "output_tokens": 22}}))
'''


class TestExternalAgentsACP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server_script = self.root / "acp_server.py"
        self.server_script.write_text(ACP_TEST_SERVER_SCRIPT, encoding="utf-8")
        os.chmod(self.server_script, 0o755)

        self.fake_agy = self.root / "agy"
        self.fake_agy.write_text(FAKE_AGY_CLI_SCRIPT, encoding="utf-8")
        os.chmod(self.fake_agy, 0o755)

        self.fake_codex = self.root / "codex"
        self.fake_codex.write_text(FAKE_CODEX_CLI_SCRIPT, encoding="utf-8")
        os.chmod(self.fake_codex, 0o755)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_acp_full_lifecycle_streaming_and_zed_config(self) -> None:
        updates_seen: list[str] = []
        client = AcpStdioClient.from_agent_server_config(
            "test-acp",
            {"command": sys.executable, "args": [str(self.server_script)], "model": "gemini-helium-high"},
            cwd=self.root,
            permission_policy=PermissionPolicy(mode="read_only"),
        )
        with client:
            res = client.run_turn(
                "hello acp world",
                cwd=self.root,
                on_update=lambda u: updates_seen.append(str(u.get("sessionUpdate"))),
            )
        self.assertEqual(res.text, "acp-ok:15")
        self.assertEqual(res.thoughts, "thinking...")
        self.assertEqual(res.session_id, "sess-acp-001")
        self.assertEqual(res.prompt_tokens, 42)
        self.assertEqual(res.completion_tokens, 12)
        self.assertEqual(len(res.tool_calls), 1)
        self.assertIn("agent_message_chunk", updates_seen)
        self.assertIn("agent_thought_chunk", updates_seen)
        self.assertIn("usage_update", updates_seen)
        self.assertEqual(res.provenance.protocol, "acp")
        self.assertTrue(is_sha256_hex(res.provenance.transcript_sha256))
        assert_no_secrets(res.to_dict())

    def test_acp_permission_guardrail_readonly_and_scoped_write(self) -> None:
        allowed_dir = self.root / "allowed_works"
        allowed_dir.mkdir()
        allowed_target = allowed_dir / "draft.json"
        denied_target = self.root / "forbidden.txt"

        # 1. read_only mode rejects everything (including allowed_target, denied_target, terminal)
        with AcpStdioClient(
            [sys.executable, str(self.server_script)],
            cwd=self.root,
            env={
                "ACP_TEST_MODE": "permission_probe",
                "ACP_ALLOWED_TARGET": str(allowed_target),
                "ACP_DENIED_TARGET": str(denied_target),
            },
            permission_policy=PermissionPolicy(mode="read_only"),
        ) as client_ro:
            res_ro = client_ro.run_turn("check permissions", cwd=self.root)
        ro_out = json.loads(res_ro.text)
        self.assertEqual(ro_out["r1"]["optionId"], "reject-once")
        self.assertEqual(ro_out["r2"]["optionId"], "reject-once")
        self.assertEqual(ro_out["r3"]["optionId"], "reject-once")
        self.assertEqual(ro_out["fs_err_code"], -32601)
        self.assertEqual([d["decision"] for d in res_ro.permission_decisions], ["reject", "reject", "reject"])

        # 2. scoped_write allows ONLY allowed_dir target; rejects outside path & terminal
        with AcpStdioClient(
            [sys.executable, str(self.server_script)],
            cwd=self.root,
            env={
                "ACP_TEST_MODE": "permission_probe",
                "ACP_ALLOWED_TARGET": str(allowed_target),
                "ACP_DENIED_TARGET": str(denied_target),
            },
            permission_policy=PermissionPolicy(mode="scoped_write", allowed_paths=[allowed_dir]),
        ) as client_sw:
            res_sw = client_sw.run_turn("check scoped permissions", cwd=self.root)
        sw_out = json.loads(res_sw.text)
        self.assertEqual(sw_out["r1"]["optionId"], "allow-once")
        self.assertEqual(sw_out["r2"]["optionId"], "reject-once")
        self.assertEqual(sw_out["r3"]["optionId"], "reject-once")
        self.assertEqual(sw_out["fs_err_code"], -32601)
        self.assertEqual([d["decision"] for d in res_sw.permission_decisions], ["allow", "reject", "reject"])

    def test_acp_auth_required_error_32000(self) -> None:
        with AcpStdioClient(
            [sys.executable, str(self.server_script)],
            cwd=self.root,
            env={"ACP_TEST_MODE": "auth_error"},
        ) as client:
            with self.assertRaises(ExternalAgentAuthRequired) as ctx:
                client.run_turn("needs login", cwd=self.root)
        self.assertEqual(ctx.exception.code, 401)

    def test_acp_cancel_preemption(self) -> None:
        with AcpStdioClient(
            [sys.executable, str(self.server_script)],
            cwd=self.root,
            env={"ACP_TEST_MODE": "slow_cancel"},
            cancel_grace_s=0.2,
        ) as client:
            client.initialize()
            sid = client.new_session(cwd=self.root)

            def _trigger_cancel() -> None:
                time.sleep(0.15)
                client.cancel(sid)

            canceller = threading.Thread(target=_trigger_cancel, daemon=True)
            canceller.start()
            t0 = time.monotonic()
            with self.assertRaises(ExternalAgentCancelled) as ctx:
                client.prompt(sid, "long running prompt", timeout=10.0)
            elapsed = time.monotonic() - t0
            canceller.join(timeout=2.0)
        self.assertEqual(ctx.exception.code, 499)
        self.assertLess(elapsed, 3.0)

    def test_headless_cli_agents_agy_and_codex_and_sdk_unavailable(self) -> None:
        agy_cli = AgyHeadlessCliAgent(binary=str(self.fake_agy), model="gemini-helium-high", cwd=self.root)
        r_agy = agy_cli.run("test prompt for agy", cwd=self.root)
        self.assertEqual(r_agy.text, "agy-cli-reply:test prompt for agy")
        self.assertEqual(r_agy.session_id, "conv-agy-7788")
        self.assertEqual(r_agy.prompt_tokens, 55)
        self.assertEqual(r_agy.completion_tokens, 19)
        self.assertEqual(r_agy.structured_output, {"ok": True, "len": 19})
        self.assertEqual(r_agy.provenance.protocol, "cli_json")
        self.assertEqual(r_agy.provenance.driver, "agy-cli")

        # Auth error from CLI maps cleanly to ExternalAgentAuthRequired(code=401)
        prev = os.environ.get("FAKE_AGY_AUTH_FAIL")
        os.environ["FAKE_AGY_AUTH_FAIL"] = "1"
        try:
            # Pass via custom command so child inherits FAKE_AGY_AUTH_FAIL cleanly
            auth_fail_script = self.root / "agy_fail"
            auth_fail_script.write_text(
                "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('Authentication required\\n')\nsys.exit(1)\n",
                encoding="utf-8",
            )
            os.chmod(auth_fail_script, 0o755)
            with self.assertRaises(ExternalAgentAuthRequired) as ctx:
                AgyHeadlessCliAgent(binary=str(auth_fail_script), cwd=self.root).run("x")
            self.assertEqual(ctx.exception.code, 401)
        finally:
            if prev is None:
                os.environ.pop("FAKE_AGY_AUTH_FAIL", None)
            else:
                os.environ["FAKE_AGY_AUTH_FAIL"] = prev

        # Codex CLI JSONL parsing
        codex_cli = GenericCliAgent("codex", binary=str(self.fake_codex), cwd=self.root)
        r_codex = codex_cli.run("hello codex", cwd=self.root)
        self.assertEqual(r_codex.text, "codex-reply:11")
        self.assertEqual(r_codex.session_id, "thr-codex-99")
        self.assertEqual(r_codex.prompt_tokens, 64)
        self.assertEqual(r_codex.completion_tokens, 22)

        # SDK graceful check when google-antigravity is not installed
        if not AntigravitySdkAgent.is_available():
            with self.assertRaises(ExternalAgentUnavailable):
                AntigravitySdkAgent().run("hello")

    def test_dual_layer_harness_with_external_acp_models_replays_100_pct(self) -> None:
        body_dir = self.root / "body"
        kernel = Kernel(body_dir, EchoModel())
        kernel.init()

        fast_acp = AcpStdioClient(
            [sys.executable, str(self.server_script)],
            cwd=self.root,
            driver_name="agy-acp-fast",
            model_name="gemini-helium-high",
        )
        slow_acp = AcpStdioClient(
            [sys.executable, str(self.server_script)],
            cwd=self.root,
            env={"ACP_TEST_MODE": "slow_meta"},
            driver_name="agy-acp-slow",
            model_name="gemini-4-hydrogen-high",
        )
        fast_model = ExternalAgentModel(fast_acp, body=kernel.body, events=kernel.events, cwd=self.root)
        slow_model = ExternalAgentModel(slow_acp, body=kernel.body, events=kernel.events, cwd=self.root)

        try:
            harness = DualLayerHarness(
                kernel,
                fast_model=fast_model,
                slow_model=slow_model,
                fast_turn_threshold=1,
            )
            fast_res = harness.fast_turn(
                "请基于工作区摘要回复",
                sources={"workspace": ["草稿：冷链调度实验"], "environment": ["噪音信号" * 40]},
            )
            self.assertTrue(fast_res["text"].startswith("acp-ok:"))
            self.assertIsNotNone(fast_model.last_provenance)
            self.assertIsNotNone(fast_model.last_provenance.blob_sha256)

            slow_res = harness.wake_slow(reason="acp_meta_control")
            self.assertTrue(slow_res["channel_changed"])
            self.assertNotIn("environment", slow_res["open_channels"])
            self.assertIn("workspace", slow_res["open_channels"])
            self.assertEqual(slow_res["next_timer_s"], 180)
            self.assertIsNotNone(slow_model.last_provenance)
            self.assertEqual(slow_model.last_provenance.protocol, "acp")
            self.assertIsNotNone(slow_model.last_provenance.blob_sha256)

            # Verify blobs & provenance ledger exist inside Body and are secret-free
            runs_raw = kernel.body.read(EXTERNAL_RUNS_LOG_PATH, "test", origin="env").decode("utf-8")
            rows = [json.loads(line) for line in runs_raw.splitlines() if line.strip()]
            self.assertEqual(len(rows), 2)
            for row in rows:
                assert_no_secrets(row)
                blob_sha = row["provenance"]["blob_sha256"]
                blob_bytes = kernel.body.blob_get(blob_sha, "test", origin="env")
                self.assertEqual(hashlib.sha256(blob_bytes).hexdigest(), blob_sha)

            # Critical invariant: replay_all(kernel) must pass 100.0%
            report = replay_all(kernel)
            self.assertEqual(report["calls"], 2)
            self.assertEqual(report["failed"], [])
            self.assertTrue(report["log_chain_ok"])
        finally:
            fast_acp.close()
            slow_acp.close()

    def test_cli_probe_and_run_acp_and_optional_live_agy(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        proc_probe = subprocess.run(
            [sys.executable, "-m", "mind_harness.external_agents", "probe"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_probe.returncode, 0, msg=proc_probe.stderr)
        probe_out = json.loads(proc_probe.stdout)
        self.assertTrue(probe_out["ok"])
        self.assertTrue(probe_out["acp_stdlib_client_ready"])
        self.assertIn("agy-acp", probe_out["agents"])

        # Test probe with isolated synthetic PATH containing our fake agy
        synth_probe = probe_external_agents(env={"PATH": str(self.root), "AGY_BIN": str(self.fake_agy)})
        self.assertTrue(synth_probe["agents"]["agy-acp"]["available"])
        self.assertEqual(synth_probe["agents"]["agy-acp"]["version"], "agy 1.2.0-test")
        self.assertEqual(synth_probe["runtime_auth_tier"], "local_cli")

        # Run CLI subcommand `run --agent acp --command-json ...`
        proc_run = subprocess.run(
            [
                sys.executable,
                "-m",
                "mind_harness.external_agents",
                "run",
                "--agent",
                "acp",
                "--command-json",
                json.dumps([sys.executable, str(self.server_script)]),
                "--cwd",
                str(self.root),
                "--prompt",
                "cli-acp-smoke",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_run.returncode, 0, msg=proc_run.stderr)
        run_out = json.loads(proc_run.stdout)
        self.assertEqual(run_out["text"], "acp-ok:13")
        self.assertEqual(run_out["provenance"]["protocol"], "acp")

        # Optional live Antigravity (agy) check when installed AND authenticated/keyed
        live_agy = find_agy_binary()
        has_agy_auth = bool(os.environ.get("GEMINI_API_KEY", "").strip()) or (
            Path.home() / ".gemini" / "antigravity-cli"
        ).is_dir()
        if live_agy and has_agy_auth:
            agent = AgyAcpAgent(binary=live_agy, model="gemini-helium-high", sandbox=True, timeout_s=30.0)
            try:
                live_res = agent.run("Reply with exactly: OK", cwd=self.root)
                self.assertTrue(bool(live_res.text.strip()))
                self.assertEqual(live_res.provenance.driver, "agy-acp")
            except ExternalAgentAuthRequired:
                # Installed but awaiting interactive `agy acp --login`: cleanly classified as 401
                pass


if __name__ == "__main__":
    unittest.main()
