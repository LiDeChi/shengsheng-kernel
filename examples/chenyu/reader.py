"""Export a portable reading copy. Uses the same trusted signal and decision sources as Desk."""
import argparse
import html
import json
from pathlib import Path
import re

HERE = Path(__file__).parent


def build(path):
    creator = HERE/"creator"
    sources = json.loads((creator/"sources.json").read_text())
    allowed = {v["url"] for v in sources.values()}

    def link(m):
        if m[2] not in allowed:
            raise ValueError("unlisted source")
        return f'<a href="{m[2]}" target="_blank" rel="noreferrer">{m[1]}</a>'

    def article(name):
        text = (creator/f"{name}.md").read_text()
        blocks = text.strip().split("\n\n")
        heading = html.escape(blocks[0].removeprefix("# "))
        body = "\n".join("<p>"+re.sub(r"\[([^\]]+)\]\(([^)]+)\)",link,html.escape(b))+"</p>" for b in blocks[1:])
        return f'<h1>{heading}</h1>\n{body}'

    page = (HERE/"reader.html").read_text()
    assets = HERE/"perception/data"
    data = {"FIRST":article("final"), "SECOND":article("transfer"),
            "SOURCE_A":sources["source_a"]["url"],"SOURCE_B":sources["source_b"]["url"],
            "POLICY":(assets/"perception/policy.json").read_text(),
            "GATE":(assets/"on_signal.js").read_text(), "DECISION":(assets/"perception/decision.js").read_text()}
    path.write_text(re.sub(r"@@([A-Z_]+)@@",lambda m:data[m[1]],page),encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output",type=Path)
    build(parser.parse_args().output)
