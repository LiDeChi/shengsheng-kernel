"""Read-only MediaWiki search and page retrieval. Only public en.wikipedia.org URLs are constructed."""
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from urllib.parse import quote, urlencode

from urllib.request import build_opener, Request, HTTPRedirectHandler
from bs4 import BeautifulSoup
from shengsheng.body import DEFAULT_PROJECT, canonical, sha256
from bridges.codex import CodexModel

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


def world_record(kernel, event):
    data = event["data"]
    path = data["path"]
    if event["type"] != "world_signal" or event["origin"] != "env" or not re.fullmatch(r"world/(search|feedback)/[a-f0-9]{64}\.json", path):
        raise ValueError("wrong world receipt")
    raw = kernel.body.read(path, "desk")
    item = json.loads(raw)
    if (not path.endswith("/" + hashlib.sha256(raw).hexdigest() + ".json") or item.get("origin") != "env"
            or item.get("kind") != data["kind"] or item.get("project") != data.get("project")):
        raise ValueError("changed world receipt")
    return item


def receipts(kernel, aid, kind):
    with kernel.lock:
        rows = []
        for event in kernel.events.read("desk"):
            if event["type"] == "world_signal" and event["data"]["kind"] == kind:
                item = world_record(kernel, event)
                if item.get("author_id") == aid:
                    rows.append((event["data"]["path"], item))
        return rows


def _public(kernel, aid, kind):
    return {path: row for path, row in receipts(kernel, aid, kind)
            if path.startswith("world/search/") and row.get("project") == DEFAULT_PROJECT}


def discover(kernel, author_id, research):
    old = {s["query"]: path for path, s in _public(kernel, author_id, "web_search").items()
           if s.get("inquiry") == research["call"]}
    searches, errors = [], []
    for query in research["queries"]:
        if query in old:
            searches.append(old[query])
            continue
        try:
            result = lookup(query)
        except (ValueError, OSError, KeyError) as exc:
            errors.append(str(exc)[:100])
            continue
        if result["hits"]:
            event = kernel.observe("search", dict(result, author_id=author_id, kind="web_search", inquiry=research["call"]))
            searches.append(event["data"]["path"])
    if not searches:
        raise ValueError(f"no available search hits: {errors}")
    return searches


def _selection(kernel, aid, plan, path):
    """Read the committed selection and its append-only revisions, never an arbitrary desk path."""
    root = f"data/authors/{aid}/"
    suffix = r"/v[0-9]{4,}\.json" if plan.get("feedback") else r"\.json"
    if not re.fullmatch("[a-z0-9_-]{1,48}", aid) or not re.fullmatch(root + "selection" + suffix, path):
        raise ValueError("wrong selection scope")
    with kernel.lock:
        events = kernel.events.verified("desk")
        if events is None:
            raise ValueError("invalid author history")
        facts = {e["data"]["receipt"] for e in events if e["type"] == "facts" and e["origin"] == "self"}
        commits = {(e["type"], p): e["data"] for e in events if e["origin"] == "self"
                   and e["data"].get("author_id") == aid for p in e["data"].get("paths", [])}

        def read(key, kind):
            raw = kernel.body.read(key, "desk", scoped=True)
            entry = commits.get((kind, key))
            if not raw or not entry:
                raise ValueError("missing author selection record")
            item = json.loads(raw)
            expected = dict(kind="facts", path=key, source=entry["source"], request=sha256(raw))
            if (not isinstance(item, dict) or item.get("call") != entry["source"]
                    or not re.fullmatch("[0-9]{6,}", item["call"])
                    or sha256(canonical(expected)) not in facts):
                raise ValueError("changed author selection record")
            return item

        if read(root + "research" + path.removeprefix(root + "selection"), "research_planned") != plan:
            raise ValueError("wrong research plan")
        base = read(path, "sources_selected")
        pages, previous = list(base["pages"]), base["call"]
        prefix = root + "supplements/" + previous + "/"
        versions = sum(kind == "sources_supplemented" and p.startswith(prefix) for kind, p in commits)
        for version in range(1, versions + 1):
            item = read(f"{prefix}{version}.json", "sources_supplemented")
            if (item["author_id"] != aid or item["project"] != DEFAULT_PROJECT or item["inquiry"] != plan["call"]
                    or item["selection"] != base["call"] or item["version"] != version or item["previous"] != previous
                    or not item["pages"] or any(p.get("selected_by") != item["call"] for p in item["pages"])):
                raise ValueError("unbound supplementary selection")
            pages.extend(item["pages"])
            previous = item["call"]
        return dict(base, pages=pages, version=versions, previous=previous)


def _supplement(kernel, aid, plan, path, selection, searches):
    used = {page["title"] for page in selection["pages"]}
    refs = [ref for ref, search in searches.items() if any(hit["title"] not in used for hit in search["hits"])]
    if not refs:
        return []
    if not isinstance(kernel.model, CodexModel) or os.getenv("ENABLE_BILLABLE_GCP_API", "false") != "false":
        raise ValueError("subscribed Codex model required")
    version = selection["version"] + 1
    event = kernel.commission("supplement", aid, searches=refs, feedback=plan.get("feedback"),
                              selection=selection["call"], previous=selection["previous"], version=version)
    current = _selection(kernel, aid, plan, path)
    if (event["type"] != "sources_supplemented" or current["version"] != version
            or current["previous"] != event["data"]["source"] or current["call"] != selection["call"]):
        raise ValueError("selection changed")
    return current["pages"][len(selection["pages"]):]


def collect(kernel, author_id, plan, selection_path, count):
    selection = _selection(kernel, author_id, plan, selection_path)
    searches = {ref: s for ref, s in _public(kernel, author_id, "web_search").items()
                if s.get("inquiry") == plan["call"] and s["query"] in plan["queries"]}

    def source(choice):
        search = searches.get(choice["source"])
        if not search or not any(hit["title"] == choice["title"] for hit in search["hits"]):
            raise ValueError("unbound selected page")
        return search

    selected = {p["title"]: p for p in selection["pages"]}
    old = {}
    for path, page in _public(kernel, author_id, "web_page").items():
        choice = selected.get(page.get("title"))
        if not choice or page.get("selection") != selection["call"] or page.get("status") != 200:
            continue
        search = source(choice)
        if (page.get("selected_by", selection["call"]) == choice.get("selected_by", selection["call"])
                and page.get("query") == search["query"] and page.get("query_sha256") == search["sha256"]):
            old[page["title"]] = path
    # Keep the original page order across retries even when a previously unavailable URL comes back.
    pages, errors = list(old.values()), []
    if len(pages) >= count:
        return pages[:count]
    def candidates():
        yield from selection["pages"]
        yield from _supplement(kernel, author_id, plan, selection_path, selection, searches)
    for choice in candidates():
        if choice["title"] in old:
            continue
        search = source(choice)
        try:
            page = article(search, choice)
        except (ValueError, OSError) as exc:
            errors.append(str(exc)[:100])
            continue
        event = kernel.observe("search", dict(page, kind="web_page", author_id=author_id, selection=selection["call"],
                                             selected_by=choice.get("selected_by", selection["call"])))
        pages.append(event["data"]["path"])
        if len(pages) == count:
            return pages
    raise ValueError(f"only {len(pages)} distinct HTTP 200 articles, need {count}: {errors}")
