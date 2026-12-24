import argparse
import json
import os
import subprocess
import sys
import time

from .kernel import Kernel
from .models import EchoModel, OpenAICompatModel
from .replay import replay_all, replay_call


def main(argv=None):
    parser = argparse.ArgumentParser(prog="shengsheng")
    parser.add_argument("--body", default=os.environ.get("SHENGSHENG_BODY", "./body"))
    parser.add_argument("--model", choices=["echo", "openai", "codex"],
                        default="openai" if os.environ.get("SHENGSHENG_API_KEY") else "echo")
    sub = parser.add_subparsers(dest="cmd", required=True)
    parser.add_argument("--evolve", action="store_true")
    sub.add_parser("pulse").add_argument("--agent", action="store_true")
    sub.add_parser("init", help="create a new body")
    say = sub.add_parser("say", help="drop a user message in the inbox")
    say.add_argument("text")
    sub.add_parser("tick", help="run the triggers once")
    run = sub.add_parser("run", help="tick forever")
    run.add_argument("--interval", type=float, default=1.0)
    replay = sub.add_parser("replay", help="rebuild recorded contexts and compare")
    replay.add_argument("call_id", nargs="?")
    sub.add_parser("ledger", help="cost totals by actor and operation")
    param = sub.add_parser("set-param", help="commit a new rule version with one value changed")
    param.add_argument("name")
    param.add_argument("value", help="JSON value")
    desk = sub.add_parser("desk", help="serve Freestyle's paired-desk protocol on loopback")
    desk.add_argument("--link", required=True, help="where to write the link file Freestyle reads")
    desk.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)
    if args.cmd == "pulse":
        from .pulse import ROOT, format_agent_pulse, pulse_payload
        payload = pulse_payload(ROOT)
        latest = payload["latest"]
        payload["culprits"] = {k: v["culprits"] for k, v in latest.get("metrics", {}).items() if v["culprits"]}
        print(format_agent_pulse(latest) if args.agent else json.dumps(payload, ensure_ascii=False))
        return 0

    if args.model == "codex":
        from .codex import CodexModel, LoginRequired
        model = CodexModel()
        if args.cmd in ("desk", "run", "tick"):
            try:
                model.check_login()
            except FileNotFoundError:
                parser.error("Install @openai/codex and run codex login")
            except (LoginRequired, OSError, subprocess.TimeoutExpired) as error:
                parser.error(str(error))
    else:
        model = EchoModel() if args.model == "echo" else OpenAICompatModel()
    kernel = Kernel(args.body, model, evolve=args.evolve)
    if args.cmd == "init":
        kernel.init()
        print(f"initialised {kernel.body.root}")
    elif args.cmd == "say":
        print(kernel.say(args.text))
    elif args.cmd == "tick":
        call_id = kernel.tick()
        print(kernel.body.path(f"outbox/{call_id}.txt").read_text() if call_id else "asleep")
    elif args.cmd == "run":
        while True:
            call_id = kernel.tick()
            if call_id:
                print(f"[{call_id}] " + kernel.body.path(f"outbox/{call_id}.txt").read_text(), flush=True)
            time.sleep(args.interval)
    elif args.cmd == "desk":
        from .desk import make_server, write_link
        if not kernel.body.exists("rules/HEAD"):
            parser.error("Initialize this body with init before pairing")
        server = make_server(kernel, args.port)
        write_link(args.link, server.server_address[1], server.token)
        print(f"desk on 127.0.0.1:{server.server_address[1]}, link file {args.link}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            try:
                with open(args.link) as link:
                    if json.load(link).get("token") == server.token:
                        os.remove(args.link)
            except (OSError, ValueError):
                pass
    elif args.cmd == "replay":
        if args.call_id:
            print(json.dumps(replay_call(kernel, args.call_id), ensure_ascii=False, indent=2))
        else:
            report = replay_all(kernel)
            print(json.dumps(report, indent=2))
            return 1 if report["failed"] or not report["log_chain_ok"] else 0
    elif args.cmd == "ledger":
        totals = {}
        for row in kernel.body.ledger_rows():
            t = totals.setdefault(f"{row['actor']}/{row['op']}", {"count": 0, "bytes": 0, "tokens": 0})
            t["count"] += 1
            t["bytes"] += row["bytes"]
            t["tokens"] += row.get("prompt_tokens", 0) + row.get("completion_tokens", 0)
        print(json.dumps(totals, indent=2, sort_keys=True))
    elif args.cmd == "set-param":
        print(kernel.rules.set_param(args.name, json.loads(args.value), "mind"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
