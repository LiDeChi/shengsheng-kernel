"""Read-only MediaWiki search and page retrieval. Only public en.wikipedia.org URLs are constructed."""
import hashlib
import json
import re
from datetime import UTC, datetime
from urllib.parse import quote, urlencode

from urllib.request import build_opener, Request, HTTPRedirectHandler
from bs4 import BeautifulSoup

BASE = "https://en.wikipedia.org"
HEADERS = {"User-Agent": "ShengshengResearch/1.0 (educational reference collector)"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def get(path):
    with build_opener(NoRedirect).open(Request(BASE + path, headers=HEADERS), timeout=20) as response:
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        buf = response.read(8_000_001)
        if len(buf) > 8_000_000:
            raise ValueError("oversize document")
        return dict(url=str(response.url), status=200, fetched_at=datetime.now(UTC).isoformat(),
                    sha256=hashlib.sha256(buf).hexdigest()), bytes(buf)


def lookup(query):
    path = "/w/api.php?" + urlencode(dict(action="query", list="search", srsearch=query, format="json"))
    receipt, raw = get(path)
    matches = json.loads(raw)["query"]["search"]
    return dict(receipt, query=query, hits=[dict(title=m["title"], pageid=m["pageid"]) for m in matches])


def article(search, hit):
    title = hit["title"]
    receipt, raw = get("/wiki/" + quote(title.replace(" ", "_"), safe="()_-"))
    doc = BeautifulSoup(raw, "html.parser")
    for block in doc.select("script,style,table,nav,sup,.mw-editsection,.noprint,.metadata"):
        block.decompose()
    paragraphs = [" ".join(p.get_text().split()) for p in doc.select("p")]
    body = "\n".join(p for p in paragraphs if p)
    excerpt = next((p for p in paragraphs if len(p) >= 120), None)
    if not excerpt or "may refer to:" in body[:250]:
        raise ValueError("no usable prose")
    excerpt = re.split(r"(?<=[.?!])\s+", excerpt[:450])[0]
    if len(excerpt) < 40:
        excerpt = body[body.index(excerpt):][:280]
    return dict(receipt, title=title, query=search["query"], query_sha256=search["sha256"],
                text_sha256=hashlib.sha256(body.encode()).hexdigest(), quote=excerpt,
                excerpt=body[max(0, body.index(excerpt)-60):body.index(excerpt)+len(excerpt)+120])


def discover(kernel, author_id):
    research = kernel.body.read_json(f"data/authors/{author_id}/research.json", "desk")
    searches = []
    for query in research["queries"][:4]:
        result = lookup(query)
        event = kernel.observe("search", dict(result, author_id=author_id, kind="web_search"))
        searches.append(event["data"]["path"])
    return searches


def collect(kernel, author_id, count, exclude=()):
    selection = kernel.body.read_json(f"data/authors/{author_id}/selection.json", "desk")
    pages, seen = [], {kernel.body.read_json(p, "desk")["title"] for p in exclude}
    for choice in selection["pages"]:
        if choice["title"] in seen:
            continue
        seen.add(choice["title"])
        search = kernel.body.read_json(choice["source"], "desk")
        try:
            page = article(search, choice)
        except (ValueError, OSError):
            continue
        event = kernel.observe("search", dict(page, kind="web_page", author_id=author_id))
        pages.append(event["data"]["path"])
        if len(pages) == count:
            return pages
    raise ValueError(f"only {len(pages)} distinct HTTP 200 articles, need {count}")
