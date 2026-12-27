"""Deterministic, content-addressed, replayable external knowledge probe.

Every retrieved document's raw bytes are stored via ``Body.blob_put`` under
``blobs/<sha256>`` (with ``origin="env"``) and indexed under
``data/world/evidence/`` so offline ``replay_all(kernel)`` reconstructs
every model wake 100% identically without touching the network.
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
import socket
from typing import Any, Callable
import urllib.request
from urllib.parse import urlsplit

from shengsheng.body import Body, canonical, sha256
from shengsheng.events import EventLog
from shengsheng.models import NoRedirect

from .schemas import assert_no_secrets, is_sha256_hex

PROBE_ACTOR = "web_probe"
PROBE_ORIGIN = "env"
EVIDENCE_DIR = "data/world/evidence"
EVIDENCE_INDEX = f"{EVIDENCE_DIR}/index.json"
EVIDENCE_LATEST_MD = f"{EVIDENCE_DIR}/latest.md"
MAX_DOC_BYTES = 65536
MAX_SNIPPET_CHARS = 280


def normalize_query(query: str) -> str:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("probe query must be a non-empty string")
    return " ".join(query.strip().lower().split())


def _strip_html(raw_html: str) -> str:
    no_script = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    plain = re.sub(r"<[^>]+>", " ", no_script)
    return " ".join(plain.split())


def _is_disallowed_ip(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_https_url(url: str, resolve_dns: bool = True) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    parsed = urlsplit(url.strip())
    if parsed.scheme != "https":
        raise ValueError(f"WebKnowledgeProbe requires https:// URL, got {url!r}")
    if parsed.username or parsed.password:
        raise ValueError("WebKnowledgeProbe forbids credentials in URL")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise ValueError(f"WebKnowledgeProbe blocks local host {host!r}")
    try:
        if _is_disallowed_ip(host):
            raise ValueError(f"WebKnowledgeProbe blocks non-public IP {host!r}")
    except ValueError as exc:
        if "WebKnowledgeProbe blocks" in str(exc):
            raise
        if resolve_dns:
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            for info in infos:
                resolved_ip = info[4][0]
                if _is_disallowed_ip(resolved_ip):
                    raise ValueError(
                        f"WebKnowledgeProbe blocks host {host!r} resolving to non-public IP {resolved_ip}"
                    )
    return url.strip()


@dataclass(frozen=True)
class ProbeDocument:
    title: str
    url: str
    snippet: str
    blob_sha256: str
    bytes: int
    mime: str = "text/plain; charset=utf-8"

    def __post_init__(self) -> None:
        if not self.title or not self.url:
            raise ValueError("ProbeDocument requires non-empty title and url")
        if not is_sha256_hex(self.blob_sha256):
            raise ValueError(f"Invalid ProbeDocument blob_sha256: {self.blob_sha256!r}")
        if self.bytes < 0:
            raise ValueError("ProbeDocument bytes must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "blob_sha256": self.blob_sha256,
            "bytes": self.bytes,
            "mime": self.mime,
        }

    def to_verified_source(self) -> dict[str, str]:
        """Convert to AuthorWorldSync verified_sources item."""
        return {
            "title": self.title,
            "url": self.url,
            "sha256": self.blob_sha256,
        }


@dataclass(frozen=True)
class ProbeRecord:
    probe_id: str
    query: str
    normalized_query: str
    query_sha256: str
    ts: float
    documents: tuple[ProbeDocument, ...]
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "query": self.query,
            "normalized_query": self.normalized_query,
            "query_sha256": self.query_sha256,
            "ts": self.ts,
            "documents": [d.to_dict() for d in self.documents],
        }

    def to_markdown(self) -> str:
        lines = [f"### Probe `{self.probe_id}` — {self.query}"]
        if not self.documents:
            lines.append("- (no matching external documents)")
        for doc in self.documents:
            lines.append(
                f"- [{doc.title}]({doc.url}) `blob:{doc.blob_sha256[:12]}` ({doc.bytes}B): {doc.snippet}"
            )
        return "\n".join(lines)


class CorpusWebFetcher:
    """Deterministic offline retrieval over a local document corpus (zero network)."""

    def __init__(self, documents: list[dict[str, Any]] | None = None) -> None:
        self.documents = list(documents or DEFAULT_OFFLINE_CORPUS)

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        tokens = set(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]", text.lower()))
        return tokens

    def __call__(self, query: str, max_results: int = 3) -> list[dict[str, Any]]:
        q_tokens = self._tokenize(query)
        q_lower = normalize_query(query)
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for doc in self.documents:
            haystack = f"{doc.get('title', '')} {doc.get('content', '')} {' '.join(doc.get('tags', []))}"
            d_tokens = self._tokenize(haystack)
            overlap = len(q_tokens & d_tokens)
            if q_lower in haystack.lower():
                overlap += 5
            if overlap > 0 or not q_tokens:
                scored.append((overlap, str(doc.get("url", "")), doc))
        if not scored and self.documents:
            for doc in self.documents[:max_results]:
                scored.append((0, str(doc.get("url", "")), doc))
        scored.sort(key=lambda item: (-item[0], item[1]))
        results: list[dict[str, Any]] = []
        for _, _, doc in scored[: max(1, max_results)]:
            content = str(doc.get("content", ""))
            snippet = str(doc.get("snippet") or content[:MAX_SNIPPET_CHARS]).strip()
            results.append({
                "title": str(doc["title"]),
                "url": str(doc["url"]),
                "content": content,
                "snippet": snippet,
                "mime": str(doc.get("mime", "text/plain; charset=utf-8")),
            })
        return results


class HttpsWebFetcher:
    """Safe HTTPS fetcher with SSRF blocking, NoRedirect, and byte cap."""

    def __init__(
        self,
        url_resolver: Callable[[str, int], list[str]] | None = None,
        timeout: int = 15,
        max_bytes: int = MAX_DOC_BYTES,
    ) -> None:
        self.url_resolver = url_resolver
        self.timeout = timeout
        self.max_bytes = max_bytes

    def __call__(self, query: str, max_results: int = 3) -> list[dict[str, Any]]:
        if query.strip().startswith("https://"):
            urls = [query.strip()]
        elif self.url_resolver is not None:
            urls = self.url_resolver(query, max_results)[: max(1, max_results)]
        else:
            raise ValueError("HttpsWebFetcher requires an https:// URL query or a configured url_resolver")
        opener = urllib.request.build_opener(NoRedirect)
        out: list[dict[str, Any]] = []
        for raw_url in urls[: max(1, max_results)]:
            safe_url = validate_public_https_url(raw_url, resolve_dns=True)
            req = urllib.request.Request(
                safe_url,
                headers={"User-Agent": "shengsheng-web-probe/1.0", "Accept": "text/plain, text/html, application/json"},
            )
            with opener.open(req, timeout=self.timeout) as resp:
                mime = resp.headers.get("Content-Type", "text/plain; charset=utf-8")
                body_bytes = resp.read(self.max_bytes)
            decoded = body_bytes.decode("utf-8", errors="replace")
            plain = _strip_html(decoded) if "html" in mime.lower() else decoded
            assert_no_secrets(plain)
            title_match = re.search(r"<title[^>]*>(.*?)</title>", decoded, flags=re.I | re.S)
            title = _strip_html(title_match.group(1)).strip() if title_match else safe_url
            out.append({
                "title": title or safe_url,
                "url": safe_url,
                "content": decoded,
                "snippet": plain[:MAX_SNIPPET_CHARS],
                "mime": mime,
            })
        return out


DEFAULT_OFFLINE_CORPUS: tuple[dict[str, Any], ...] = (
    {
        "title": "Municipal Cold-Chain Logistics Resilience Report 2026",
        "url": "https://archive.example.org/reports/cold-chain-resilience-2026",
        "content": (
            "Primary archival record on municipal cold-chain distribution under grid curtailment: "
            "backup ammonia chillers maintained -18C for 38 hours while neighborhood dispatch hubs "
            "prioritized insulin and perishable staples."
        ),
        "tags": ["cold-chain", "crisis", "logistics", "grid", "冷链", "停电", "民生"],
    },
    {
        "title": "Timber Pavilion Acoustic & Structural Survey (Yingzao Fashi Folio)",
        "url": "https://museum.example.org/surveys/yingzao-timber-acoustics",
        "content": (
            "Measured dougong bracket mortise resonance at 196-224 Hz under ambient courtyard rain, "
            "with public-domain architectural elevation plates and cedar moisture telemetry."
        ),
        "tags": ["architecture", "timber", "music", "acoustics", "建筑", "斗拱", "声学"],
    },
    {
        "title": "Household Automation Fatigue & Craft Revival Field Notes",
        "url": "https://fieldnotes.example.org/2026/automation-fatigue-craft",
        "content": (
            "Longitudinal interviews across 42 independent creators show heightened skepticism toward "
            "unverified synthetic feeds and strong preference for playable, tactile micro-artifacts."
        ),
        "tags": ["ai", "creator", "fatigue", "game", "interactive", "作者", "创作", "交互"],
    },
)


class WebKnowledgeProbe:
    """Content-addressed web knowledge probe backed by Body blobs and evidence index."""

    def __init__(
        self,
        body: Body,
        events: EventLog | None = None,
        fetcher: Callable[[str, int], list[dict[str, Any]]] | None = None,
        replay_only: bool = False,
    ) -> None:
        self.body = body
        self.events = events
        self.fetcher = fetcher if fetcher is not None else CorpusWebFetcher()
        self.replay_only = replay_only

    @staticmethod
    def query_digest(query: str, max_results: int = 3) -> tuple[str, str, str]:
        norm = normalize_query(query)
        digest = sha256(canonical({"query": norm, "max_results": int(max_results)}))
        return norm, digest, digest[:16]

    def _load_cached(self, record_rel: str) -> ProbeRecord:
        saved = self.body.read_json(record_rel, PROBE_ACTOR, origin=PROBE_ORIGIN)
        docs: list[ProbeDocument] = []
        for item in saved["documents"]:
            doc = ProbeDocument(**item)
            raw = self.body.blob_get(doc.blob_sha256, PROBE_ACTOR, origin=PROBE_ORIGIN)
            if sha256(raw) != doc.blob_sha256 or len(raw) != doc.bytes:
                raise ValueError(f"Corrupted blob {doc.blob_sha256} for evidence {record_rel}")
            docs.append(doc)
        return ProbeRecord(
            probe_id=saved["probe_id"],
            query=saved["query"],
            normalized_query=saved["normalized_query"],
            query_sha256=saved["query_sha256"],
            ts=saved["ts"],
            documents=tuple(docs),
            cached=True,
        )

    def probe(self, query: str, max_results: int = 3, force_refresh: bool = False) -> ProbeRecord:
        if type(max_results) is not int or not (1 <= max_results <= 10):
            raise ValueError("max_results must be an int in [1, 10]")
        norm, q_sha, probe_id = self.query_digest(query, max_results)
        record_rel = f"{EVIDENCE_DIR}/{probe_id}.json"
        if self.body.exists(record_rel) and (not force_refresh or self.replay_only):
            return self._load_cached(record_rel)
        if self.replay_only:
            raise LookupError(f"WebKnowledgeProbe replay_only: no stored evidence at {record_rel}")

        fetched = self.fetcher(query, max_results)
        docs: list[ProbeDocument] = []
        for raw_doc in fetched[:max_results]:
            assert_no_secrets(raw_doc)
            title = str(raw_doc["title"]).strip()
            url = str(raw_doc["url"]).strip()
            content = raw_doc.get("content", "")
            raw_bytes = content if isinstance(content, bytes) else str(content).encode("utf-8")
            raw_bytes = raw_bytes[:MAX_DOC_BYTES]
            digest = self.body.blob_put(raw_bytes, PROBE_ACTOR, origin=PROBE_ORIGIN)
            snippet = str(raw_doc.get("snippet") or raw_bytes.decode("utf-8", errors="replace")[:MAX_SNIPPET_CHARS]).strip()
            snippet = " ".join(snippet.split())[:MAX_SNIPPET_CHARS]
            docs.append(
                ProbeDocument(
                    title=title,
                    url=url,
                    snippet=snippet,
                    blob_sha256=digest,
                    bytes=len(raw_bytes),
                    mime=str(raw_doc.get("mime", "text/plain; charset=utf-8")),
                )
            )

        record = ProbeRecord(
            probe_id=probe_id,
            query=query.strip(),
            normalized_query=norm,
            query_sha256=q_sha,
            ts=self.body.clock(),
            documents=tuple(docs),
            cached=False,
        )
        self.body.write_json(record_rel, record.to_dict(), PROBE_ACTOR, origin=PROBE_ORIGIN)

        index = self.body.read_json(EVIDENCE_INDEX, PROBE_ACTOR, default={"probes": {}}, origin=PROBE_ORIGIN)
        index.setdefault("probes", {})[probe_id] = {
            "probe_id": probe_id,
            "query": record.query,
            "normalized_query": norm,
            "query_sha256": q_sha,
            "ts": record.ts,
            "record_path": record_rel,
            "doc_sha256s": [d.blob_sha256 for d in docs],
        }
        self.body.write_json(EVIDENCE_INDEX, index, PROBE_ACTOR, origin=PROBE_ORIGIN)

        self._refresh_latest_markdown(index, latest_probe_id=probe_id)
        if self.events is not None:
            self.events.append(
                "web_probe",
                {
                    "probe_id": probe_id,
                    "query": record.query,
                    "query_sha256": q_sha,
                    "doc_sha256s": [d.blob_sha256 for d in docs],
                },
                PROBE_ACTOR,
                origin=PROBE_ORIGIN,
            )
        return record

    def _refresh_latest_markdown(self, index: dict[str, Any], latest_probe_id: str, limit: int = 4) -> None:
        probes = list((index.get("probes") or {}).values())
        probes.sort(key=lambda row: (row["probe_id"] != latest_probe_id, -float(row.get("ts", 0)), row["probe_id"]))
        sections: list[str] = []
        for entry in probes[:limit]:
            rec = self._load_cached(entry["record_path"])
            sections.append(rec.to_markdown())
        md = "\n\n".join(sections) + ("\n" if sections else "")
        self.body.write(EVIDENCE_LATEST_MD, md.encode("utf-8"), PROBE_ACTOR, origin=PROBE_ORIGIN)

    def read_document_bytes(self, blob_sha256: str) -> bytes:
        if not is_sha256_hex(blob_sha256):
            raise ValueError(f"Invalid sha256 digest: {blob_sha256!r}")
        raw = self.body.blob_get(blob_sha256, PROBE_ACTOR, origin=PROBE_ORIGIN)
        if sha256(raw) != blob_sha256:
            raise ValueError(f"Blob integrity mismatch for {blob_sha256}")
        return raw

    def list_evidence(self) -> list[dict[str, Any]]:
        index = self.body.read_json(EVIDENCE_INDEX, PROBE_ACTOR, default={"probes": {}}, origin=PROBE_ORIGIN)
        rows = list((index.get("probes") or {}).values())
        rows.sort(key=lambda r: (float(r.get("ts", 0)), r["probe_id"]))
        return rows
