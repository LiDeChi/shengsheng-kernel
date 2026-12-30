"""Only the host resolves body paths. CLI handles flags, rendering and loopback lifetime."""
from bridges import cli


def bind(root, model, evolve):
    from .assembler import ledger_totals
    from .desk import make_server
    from .kernel import Kernel
    from .replay import replay_call, replay_all
    k = Kernel(root, model, evolve=evolve, exclusive=model is not None)

    def tick():
        call = k.tick()
        return call, k.body.path(f"outbox/{call}.txt").read_text() if call else "asleep"

    return {"init": k.init, "say": k.say, "tick": tick, "disable": k.disable_autonomous,
            "authorize": k.authorize,
            "set-param": lambda name, value: k.rules.set_param(name, value, "mind"),
            "ready": lambda: k.body.exists("rules/HEAD"), "desk": lambda port: make_server(k, port),
            "replay": lambda call: replay_call(k, call) if call else replay_all(k),
            "ledger": lambda: ledger_totals(k.body.ledger_rows(), lambda row: f"{row['actor']}/{row['op']}")}


def main(argv=None):
    return cli.main(bind, argv)


if __name__ == "__main__":
    raise SystemExit(main())
