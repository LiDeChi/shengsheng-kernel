import argparse, json, os, subprocess, time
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
    for name in ("init", "tick", "ledger"): sub.add_parser(name)
    sub.add_parser("say").add_argument("text")
    sub.add_parser("run").add_argument("--interval", type=float, default=1.0)
    sub.add_parser("replay").add_argument("call_id", nargs="?")
    param = sub.add_parser("set-param")
    param.add_argument("name")
    param.add_argument("value", type=json.loads)
    desk = sub.add_parser("desk")
    desk.add_argument("--link", type=Path, required=True)
    desk.add_argument("--port", type=int, default=0)
    cmd = (args := parser.parse_args(argv)).cmd
    if cmd == "pulse": return print_pulse(ROOT, args.agent)
    model = MODELS[args.model]() if cmd in ("desk", "run", "tick") else EchoModel()
    if isinstance(model, CodexModel):
        try: model.check_login()
        except (LoginRequired, OSError, subprocess.TimeoutExpired) as error: parser.error(str(error))
    kernel = Kernel(args.body, model, evolve=args.evolve or cmd in ("desk", "replay"))
    if cmd == "init":
        kernel.init()
        print(f"initialised {kernel.body.root}")
    elif cmd == "say": print(kernel.say(args.text))
    elif cmd in ("tick", "run"):
        while True:
            call_id = kernel.tick()
            output = kernel.body.path(f"outbox/{call_id}.txt").read_text() if call_id else "asleep"
            if cmd == "tick": return print(output)
            if call_id: print(f"[{call_id}] {output}", flush=True)
            time.sleep(args.interval)
    elif cmd == "desk":
        from .desk import make_server, write_link
        from scripts.verify_archive import verify_archive
        from scripts.upgrade_paper import upgrade_paper
        verify_archive()
        if not kernel.body.exists("rules/HEAD"): parser.error("Initialize this body with init before pairing")
        upgrade_paper(kernel.body)
        with make_server(kernel, args.port) as server:
            write_link(args.link, server.server_port, server.token)
            print(f"desk on 127.0.0.1:{server.server_port}, link file {args.link}", flush=True)
            try:
                with suppress(KeyboardInterrupt): server.serve_forever()
            finally:
                with suppress(OSError, ValueError):
                    if json.loads(args.link.read_text()).get("token") == server.token: args.link.unlink()
    elif cmd == "replay":
        report = replay_call(kernel, args.call_id) if args.call_id else replay_all(kernel)
        print(json.dumps(report, ensure_ascii=not args.call_id, indent=2))
        return int(not args.call_id and bool(report["failed"] or not report["log_chain_ok"]))
    elif cmd == "ledger": print(json.dumps(ledger_totals(kernel.body.ledger_rows(), lambda row: f"{row['actor']}/{row['op']}"), indent=2, sort_keys=True))
    elif cmd == "set-param": print(kernel.rules.set_param(args.name, args.value, "mind"))
    return 0


if __name__ == "__main__": raise SystemExit(main())
