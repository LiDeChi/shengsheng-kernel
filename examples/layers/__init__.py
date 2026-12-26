"""A per-body evidence view. One immutable source ledger, one replaceable list of pointers."""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import math
import re

from shengsheng.desk import Desk
from shengsheng.process import LISTENER, dereference


def terms(text):
    """Keep identifiers intact, but also index adjacent Han characters."""
    chunks = re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+(?:[-_][a-z0-9]+)*", text.casefold())
    return [v for word in chunks for v in (
        [word[i:i+2] for i in range(len(word)-1)] if len(word)>1 and '\u3400' <= word[0] <= '\u9fff' else [word])]


@dataclass(frozen=True)
class Record:
    ref: str
    text: str
    key: str = ""
    version: int = 0
    scope: str = ""

    def line(self):
        # A physical line is the kernel's smallest dereferenceable unit.
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":")).replace(
            "\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\x85", "\\u0085")


class Evidence:
    """Only an explicitly versioned key can supersede a record in its own scope."""
    def __init__(self, rows):
        self.rows = tuple(rows)
        self.positions = {r.ref:i for i,r in enumerate(self.rows,1)}
        if len(self.positions) != len(self.rows) or any(not r.ref or not isinstance(r.text, str)
                or type(r.version) is not int or r.version < 0 for r in self.rows):
            raise ValueError("each source needs a unique reference, text and nonnegative integer version")
        self.raw = "\n".join(r.line() for r in self.rows)
        self.path = "data/sources/" + sha256(self.raw.encode()).hexdigest() + ".jsonl"
        newest = defaultdict(int)
        for r in self.rows:
            if r.key:
                newest[r.scope,r.key] = max(r.version, newest[r.scope,r.key])
        self.active = [r for r in self.rows if not r.key or r.version == newest[r.scope,r.key]]
        self.index = defaultdict(list)
        for i,r in enumerate(self.active):
            words = terms(r.text)
            for word,count in Counter(words).items():
                self.index[word].append((i,count,len(words)))

    def select(self, query, k=5, *, scope=None, chars=6000):
        if k < 1 or chars < 1:
            raise ValueError("positive limits required")
        totals = Counter()
        for word in set(terms(query)):
            matches = self.index.get(word, ())
            weight = math.log((len(self.active)+1)/(len(matches)+.5))
            for i,count,size in matches:
                totals[i] += weight * count/(count + .6 + size/24)
        picked = []
        for i in sorted(totals, key=lambda j:(totals[j], j), reverse=True):
            r = self.active[i]
            if scope is not None and r.scope != scope:
                continue
            if len(r.line()) <= chars:
                picked.append(r)
                chars -= len(r.line())
            if len(picked) == k:
                break
        return picked

    def pointer(self, ref):
        n = self.positions[ref]
        return f"{self.path}#L{n}-L{n}"

    def attach(self, kernel, brief, selected):
        """Install in an isolated body. Never replace another listener's authorizations."""
        if kernel.body.exists(LISTENER):
            raise ValueError("use a dedicated body")
        pointers = [self.pointer(r.ref) for r in selected]
        spec = json.dumps(dict(brief=brief, pointers=pointers), ensure_ascii=False)
        kernel._evolve(dict(writes={self.path:self.raw, LISTENER:spec}), "designer")
        return pointers

    def expand(self, kernel, ref):
        row = dereference(self.pointer(ref), lambda p:kernel.body.read(p,"mind"))
        if row != self.rows[self.positions[ref]-1].line():
            raise ValueError("source changed")
        return json.loads(row)

    def ask(self, kernel, brief, query, **limits):
        """One delegation. Use a fresh kernel so no other project inherits these permissions."""
        selected = self.select(query, **limits)
        self.attach(kernel, brief, selected)
        return turn(kernel, query)


def turn(kernel, query):
    desk = Desk(kernel)
    return desk.turn(dict(op="turn", user=query, requestId="ask", projectId="proj-default",
                          mindId=desk.mind_id, version=int(kernel.rules.head("desk")), sources={}, surfaceTools=[]))
