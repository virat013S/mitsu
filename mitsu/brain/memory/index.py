"""Local document-memory index: TF-IDF search over workspace text docs.

A dependency-free stand-in for a vector store: documents are indexed
by term frequencies, queries score by tf-idf, and the index persists
in the data dir (token counts only — snippets are re-read from the
source files at search time). Long-term memory facts are always
searchable alongside workspace documents.
"""
from __future__ import annotations

import json
import math as _math
import math
import difflib
import re
import time
from pathlib import Path

from ...core.paths import data_dir

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
              ".tox", "dist", "build"}
_EXTS = {".md", ".txt", ".rst", ".py"}
_MAX_FILE = 200_000
_MAX_DOCS = 300
_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "your", "you",
    "are", "can", "will", "should", "have", "has", "into", "about",
}


def _tokens(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9][a-z0-9_-]{1,}", (text or "").lower()):
        if w in _STOP:
            continue
        if len(w) > 4 and w.endswith("ies"):
            w = w[:-3] + "y"
        elif len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def _iter_docs(workspace: str):
    root = Path(workspace or "").expanduser()
    if not root.is_dir():
        return
    count = 0
    for path in sorted(root.rglob("*")):
        if count >= _MAX_DOCS:
            break
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() not in _EXTS or not path.is_file():
            continue
        try:
            if path.stat().st_size > _MAX_FILE:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        count += 1
        title = path.name
        for line in text.splitlines()[:20]:
            if line.startswith("# "):
                title = line[2:].strip()[:120]
                break
        yield {"path": str(path), "title": title,
               "tokens": _term_freqs(text),
               "lines": _line_buckets(text)}


def _line_buckets(text: str) -> dict[str, list[str]]:
    """Token -> snippets of lines containing it (capped), so vector-ish
    recall can show WHY a line matched, not just a document."""
    buckets: dict[str, list[str]] = {}
    for line in (text or "").splitlines():
        clean = " ".join(line.split()).strip()
        if not clean:
            continue
        for tok in set(_tokens(clean)):
            bucket = buckets.setdefault(tok, [])
            if len(bucket) < 3 and clean[:160] not in bucket:
                bucket.append(clean[:160])
    return buckets


def _term_freqs(text: str) -> dict[str, int]:
    freqs: dict[str, int] = {}
    for tok in _tokens(text):
        freqs[tok] = freqs.get(tok, 0) + 1
    return freqs


def _index_path() -> Path:
    return data_dir() / "memory_index.json"


def _load_saved(workspace: str) -> dict | None:
    try:
        data = json.loads(_index_path().read_text())
        if data.get("workspace") == workspace and isinstance(data.get("docs"), list):
            return data
    except Exception:
        pass
    return None


def build_index(workspace: str) -> dict:
    docs = list(_iter_docs(workspace))
    index = {"workspace": workspace, "built": time.time(), "docs": docs}
    try:
        _index_path().parent.mkdir(parents=True, exist_ok=True)
        _index_path().write_text(json.dumps(index))
        try:
            _index_path().chmod(0o600)
        except OSError:
            pass
    except Exception:
        pass
    return index


def _hash_vector(freqs: dict, dim: int = 512) -> dict[int, float]:
    """Signed hashing vector (hashing trick): cheap semantic-ish leg
    that tolerates morphology/typos better than exact tokens."""
    import hashlib as _hl
    vec: dict[int, float] = {}
    for tok, count in (freqs or {}).items():
        h = int.from_bytes(_hl.md5(tok.encode()).digest()[:4], "little")
        idx = h % dim
        sign = 1.0 if (h >> 31) & 1 else -1.0
        vec[idx] = vec.get(idx, 0.0) + sign * (1 + _math.log1p(count))
    return vec


def _cosine(a: dict, b: dict) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0.0) for k, v in a.items())
    na = _math.sqrt(sum(v * v for v in a.values()))
    nb = _math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def _snippet(path: str, terms: list[str]) -> str:
    try:
        lines = Path(path).read_text(
            encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in lines:
        low = line.lower()
        if any(t in low for t in terms):
            return " ".join(line.split()).strip()[:200]
    return ""


def search_documents(query: str, workspace: str = "", mem=None,
                     limit: int = 5) -> list[dict]:
    """Search workspace docs (TF-IDF) plus remembered facts by substring."""
    terms = list(dict.fromkeys(_tokens(query)))
    results: list[dict] = []
    if terms and workspace:
        index = _load_saved(workspace) or build_index(workspace)
        docs = index.get("docs") or []
        n = max(1, len(docs))
        df: dict[str, int] = {}
        for doc in docs:
            for term in doc.get("tokens") or {}:
                df[term] = df.get(term, 0) + 1
        scored = []
        for doc in docs:
            freqs = doc.get("tokens") or {}
            score = 0.0
            for term in terms:
                tf = freqs.get(term, 0)
                if tf:
                    idf = math.log(1 + n / max(1, df.get(term, 1)))
                    score += (1 + math.log(tf)) * idf
                else:
                    # Hybrid fuzzy leg: near-miss tokens (typos and
                    # ASR-style misspellings) earn partial credit.
                    for tok, tcount in freqs.items():
                        if abs(len(tok) - len(term)) <= 2 and difflib.SequenceMatcher(
                                None, term, tok).ratio() >= 0.82:
                            idf = math.log(1 + n / max(1, df.get(tok, 1)))
                            score += 0.5 * (1 + math.log(tcount)) * idf
                            break
            if score > 0:
                qvec = _hash_vector({t: 1 for t in terms})
                dvec = doc.get("_vec") or _hash_vector(freqs)
                score += 2.0 * max(0.0, _cosine(qvec, dvec))
                scored.append((score, doc))
        scored.sort(key=lambda pair: -pair[0])
        for score, doc in scored[:limit]:
            buckets = doc.get("lines") or {}
            best_line = ""
            for term in terms:
                hits = buckets.get(term) or []
                if hits:
                    best_line = hits[0]
                    break
            results.append({
                "path": doc.get("path", ""), "title": doc.get("title", ""),
                "score": round(score, 3),
                "snippet": best_line or _snippet(doc.get("path", ""), terms),
                "source": "document",
            })
    if mem is not None and terms:
        for item in getattr(mem, "long_term", []) or []:
            fact = str(item.get("fact") or "")
            low = fact.lower()
            if any(t in low for t in terms):
                results.append({"path": "memory", "title": "Remembered fact",
                                "score": 0, "snippet": fact[:200],
                                "source": "memory"})
                if len(results) >= limit + 5:
                    break
    return results[:limit]
