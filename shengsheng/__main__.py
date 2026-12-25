import argparse
import json
import os
import subprocess
import time
from contextlib import suppress
from pathlib import Path

from .assembler import ledger_totals
from .codex import CodexModel, LoginRequired
from .kernel import Kernel
from .models import EchoModel, OpenAICompatModel
from .pulse import ROOT, print_pulse
from .replay import replay_all, replay_call

MODELS = {"echo": EchoModel, "openai": OpenAICompatModel, "codex": CodexModel}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="shengsheng")
    parser.add_argument("--body", default=os.getenv("SHENGSHENG_BODY", "./body"))
    parser.add_argument("--model", choices=MODELS, default="openai" if os.getenv("SHENGSHENG_API_KEY") else "echo")
    parser.add_argument("--evolve", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pulse").add_argument("--agent", action="store_true")
    sub.add_parser("init", help="create a new body")
    sub.add_parser("say", help="drop a user message in the inbox").add_argument("text")
    sub.add_parser("tick", help="run the triggers once")
    sub.add_parser("run", help="tick forever").add_argument("--interval", type=float, default=1.0)
    sub.add_parser("replay", help="rebuild recorded contexts and compare").add_argument("call_id", nargs="?")
    sub.add_parser("ledger", help="cost totals by actor and operation")
    param = sub.add_parser("set-param", help="commit a new rule version with one value changed")
    param.add_argument("name")
    param.add_argument("value", type=json.loads, help="JSON value")
    desk = sub.add_parser("desk", help="serve Freestyle's paired-desk protocol on loopback")
    desk.add_argument("--link", type=Path, required=True, help="where to write the link file Freestyle reads")
    desk.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)
    cmd = args.cmd
    if cmd == "pulse":
        print_pulse(ROOT, args.agent)
        return 0

    model = MODELS[args.model]() if cmd in ("desk", "run", "tick") else EchoModel()
    if isinstance(model, CodexModel):
        try:
            model.check_login()
        except FileNotFoundError:
            parser.error("Install @openai/codex and run codex login")
        except (LoginRequired, OSError, subprocess.TimeoutExpired) as error:
            parser.error(str(error))
    kernel = Kernel(args.body, model, evolve=args.evolve)
    if cmd == "init":
        kernel.init()
        print(f"initialised {kernel.body.root}")
    elif cmd == "say":
        print(kernel.say(args.text))
    elif cmd in ("tick", "run"):
        while True:
            call_id = kernel.tick()
            output = kernel.body.path(f"outbox/{call_id}.txt").read_text() if call_id else "asleep"
            if cmd == "tick":
                print(output)
                break
            if call_id:
                print(f"[{call_id}] {output}", flush=True)
            time.sleep(args.interval)
    elif cmd == "desk":
        from .desk import make_server, write_link
        if not kernel.body.exists("rules/HEAD"):
            parser.error("Initialize this body with init before pairing")
        with make_server(kernel, args.port) as server:
            port = server.server_address[1]
            write_link(args.link, port, server.token)
            print(f"desk on 127.0.0.1:{port}, link file {args.link}", flush=True)
            try:
                with suppress(KeyboardInterrupt):
                    server.serve_forever()
            finally:
                with suppress(OSError, ValueError):
                    if json.loads(args.link.read_text()).get("token") == server.token:
                        args.link.unlink()
    elif cmd == "replay":
        report = replay_call(kernel, args.call_id) if args.call_id else replay_all(kernel)
        print(json.dumps(report, ensure_ascii=not args.call_id, indent=2))
        return int(not args.call_id and bool(report["failed"] or not report["log_chain_ok"]))
    elif cmd == "ledger":
        totals = ledger_totals(kernel.body.ledger_rows(), lambda row: f"{row['actor']}/{row['op']}")
        print(json.dumps(totals, indent=2, sort_keys=True))
    elif cmd == "set-param":
        print(kernel.rules.set_param(args.name, args.value, "mind"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
