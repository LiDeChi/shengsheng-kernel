"""Parse command options, select one backend and manage the local pairing file."""
import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess
import time
from metrics.pulse import ROOT, print_pulse


def main(bind, argv):
    parser = argparse.ArgumentParser(prog="shengsheng")
    parser.add_argument("--body", default=os.getenv("SHENGSHENG_BODY", "./body"))
    parser.add_argument("--model", choices=("echo", "openai", "codex"), default="openai" if os.getenv("SHENGSHENG_API_KEY") else "echo")
    parser.add_argument("--evolve", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pulse").add_argument("--agent", action="store_true")
    startup = sub.add_parser("init", help="create a new body").add_mutually_exclusive_group()
    startup.add_argument("--autonomous", action="store_true", help="permit one initial wake and future self-scheduled actions")
    startup.add_argument("--workspace", choices=("fixed", "notes", "programs"),
                         help="read-only foreground; set the maximum write scope of separately approved offline activity")
    sub.add_parser("say", help="drop a user message in the inbox").add_argument("text")
    tick = sub.add_parser("tick", help="run the triggers once")
    decision = tick.add_mutually_exclusive_group()
    decision.add_argument("--disable-autonomous", action="store_true", help="permanently stop autonomous work without running a turn")
    decision.add_argument("--enable-autonomous", action="store_true", help="issue the first offline permit for this workspace")
    tick.add_argument("--observe", action="append", metavar="RECEIPT",
                      help="also allow the exact original text of this authenticated foreground reply's input")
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

    disable = getattr(args, "disable_autonomous", False)
    if cmd == "tick" and args.observe and not args.enable_autonomous:
        parser.error("--observe needs --enable-autonomous")
    if cmd not in ("desk", "run", "tick") or disable:
        model = None
    elif args.model == "echo":
        from .echo import EchoModel
        model = EchoModel()
    elif args.model == "openai":
        from .openai_model import OpenAICompatModel
        model = OpenAICompatModel()
    else:
        from .codex import CodexModel, LoginRequired
        model = CodexModel()
        try:
            model.check_login()
        except FileNotFoundError:
            parser.error("Install @openai/codex and run codex login")
        except (LoginRequired, OSError, subprocess.TimeoutExpired) as error:
            parser.error(str(error))
    # The parser never receives a kernel, a live body or a file reader.
    actions = bind(args.body, model, args.evolve)
    if cmd == "init":
        if args.autonomous and not args.evolve:
            parser.error("--autonomous requires --evolve")
        actions["init"](autonomous=args.autonomous, **({"workspace": args.workspace} if args.workspace else {}))
        print(f"initialised {Path(args.body).resolve()}")
    elif cmd == "say":
        print(actions["say"](args.text))
    elif cmd == "set-param":
        print(actions["set-param"](args.name, args.value))
    elif disable:
        actions["disable"]()
        print("autonomous operation disabled")
    elif cmd in ("tick", "run"):
        if cmd == "tick" and args.enable_autonomous:
            actions["authorize"](args.observe or [])
        ticks(actions["tick"], getattr(args, "interval", None))
    elif cmd == "desk":
        if not actions["ready"]():
            parser.error("Initialize this body with init before pairing")
        serve(actions["desk"](args.port),args.link)
    elif cmd == "ledger":
        print(json.dumps(actions["ledger"](), indent=2, sort_keys=True))
    elif cmd == "replay":
        report = actions["replay"](args.call_id)
        print(json.dumps(report, ensure_ascii=not args.call_id, indent=2))
        if args.call_id:
            return int(not (report["stored_ok"] and report["derived_ok"]))
        return int(not report["calls"] or bool(report["failed"]) or not report["log_chain_ok"])
    return 0


def serve(server, link):
    from .loopback import write_link
    with server:
        port = server.server_address[1]
        write_link(link, port, server.token)
        print(f"desk on 127.0.0.1:{port}, link file {link}", flush=True)
        try:
            with suppress(KeyboardInterrupt):
                server.serve_forever()
        finally:
            with suppress(OSError, ValueError):
                if json.loads(link.read_text()).get("token") == server.token:
                    link.unlink()


def ticks(tick, interval):
    while True:
        call_id, output = tick()
        if interval is None:
            print(output)
            return
        if call_id:
            print(f"[{call_id}] {output}", flush=True)
        time.sleep(interval)
