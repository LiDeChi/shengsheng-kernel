"""JSON framing for a single isolated JS invocation. No filesystem or body handle."""
import json


def packet(code, fields, readers, encode):
    keys = sorted(fields)
    # JSON string values escape literal line breaks. Code occupies the untouched tail.
    return b"\n".join([encode([list(readers), keys]), *(encode(fields[k]) for k in keys), code.encode()])


def bind_json(ctx, pipe, wrap, assign):
    header, _, data = pipe.recv_bytes().decode().partition("\n")
    names, keys = json.loads(header)
    *values, code = data.split("\n", len(keys))

    def callback(name):
        # args comes from the pristine JSON.stringify. The host parses and dispatches
        # it once. Do not convert individual JS strings through a C string.
        prefix = b"[" + json.dumps(name).encode() + b","
        def read(args):
            pipe.send_bytes(prefix + args.encode() + b",null]")
            return pipe.recv_bytes().decode()
        return read

    for name in names:
        ctx.add_callable(name, callback(name))
        ctx.set(name, wrap(ctx.get(name)))
    for name, value in zip(keys, values, strict=True):
        assign(name, value)
    return code
