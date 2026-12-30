"""Read-only local source map. Run with python3 scripts/context-map/serve.py."""
import argparse
import ast
import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PKG = ROOT / "shengsheng"
LAUNCH = ROOT / "scripts/start-freestyle.sh"


def scan():
    paths = [*sorted(PKG.glob("*.py")), PKG / "defaults.json", PKG / "assembly.schema.json", PKG / "assemble.js"]
    if LAUNCH.exists():
        paths.append(LAUNCH)
    files = {p.name: p.read_text() for p in paths}
    files.update({f"assembly/{p.name}": p.read_text() for p in sorted((PKG / "assembly").glob("*.js"))})
    revision = hashlib.sha256(json.dumps(files).encode()).hexdigest()[:10]
    nodes = {}
    for name, src in files.items():
        if not name.endswith(".py"):
            continue
        lines = src.splitlines()
        for f in ast.walk(ast.parse(src, filename=name)):
            if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            key = name[:-3] + "." + f.name
            calls = []
            for c in sorted((n for n in ast.walk(f) if isinstance(n, ast.Call)), key=lambda n: (n.lineno, n.col_offset)):
                if isinstance(c.func, (ast.Name, ast.Attribute)):
                    calls.append([ast.unparse(c.func), c.lineno])
            nodes[key] = dict(file=name, line=f.lineno, code="\n".join(lines[f.lineno-1:f.end_lineno]), calls=calls)
    # Resolve only unambiguous project-local names. Keep all call sites in the inspector.
    by_name = {}
    for key in nodes:
        nodes[key]["hash"] = hashlib.sha256(nodes[key]["code"].encode()).hexdigest()[:8]
        by_name.setdefault(key.split(".")[-1], []).append(key)
    for key, node in nodes.items():
        edges = node["edges"] = {}
        for call, line in node["calls"]:
            matches = by_name.get(call.split(".")[-1], [])
            if len(matches) == 1 and ('.' not in call or call.startswith(("self.", "view.", "kernel.", "desk."))):
                edges.setdefault(matches[0], line)
    for name, src in files.items():
        if name.endswith(".js"):
            nodes[name] = dict(file=name, line=1, code=src, edges={})
    launch = next((s.strip() for s in files.get(LAUNCH.name, "").splitlines() if '"desk"' in s and '"--model"' in s), "")
    return dict(rev=revision, nodes=nodes, launch=launch, template=files["assemble.js"], defaults=json.loads(files["defaults.json"]),
                channels=json.loads(files["assembly.schema.json"])["properties"]["channels"]["required"])


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def do_GET(self):
        if self.headers.get("Host") not in ("localhost:8769", "127.0.0.1:8769") or self.path not in ("/", "/map"):
            return self.send_error(404)
        if self.path == "/":
            payload = (HERE / "index.html").read_bytes()
            mime = "text/html"
        else:
            try:
                data = scan()
            except (ValueError, SyntaxError, OSError, KeyError) as exc:
                data = {"error": str(exc)}
            payload = json.dumps(data, ensure_ascii=False).encode()
            mime = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", type=Path, help="Save a self-contained HTML snapshot")
    args = parser.parse_args()
    if args.export:
        template = (HERE / "index.html").read_text()
        snapshot = json.dumps(scan(), ensure_ascii=False).replace("<", r"\u003c")
        args.export.write_text(template.replace("const snapshot=null", "const snapshot=" + snapshot))
        raise SystemExit
    print("http://127.0.0.1:8769", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 8769), Handler).serve_forever()
