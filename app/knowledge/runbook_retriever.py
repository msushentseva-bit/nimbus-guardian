"""Pluggable Knowledge Base & Runbook RAG retriever for Nimbus Connect Guardian.

Indexes ``data/kb/*.md`` and ``data/policies/troubleshooting_sop.md`` by markdown
heading and supports two retrieval backends:
- ``local`` (default): persistent stdlib SQLite FTS5 / BM25 index at
  ``.local/runbooks.db`` requiring zero external ML libraries or cloud credentials.
- ``vertex_embeddings``: embeds chunks and queries with ``gemini-embedding-001``
  via ``google-genai``, persists vectors in SQLite, and ranks by cosine similarity.

CLI usage:
    uv run python -m app.knowledge.runbook_retriever --rebuild
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import logging
import math
import re
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.config import DATA_DIR, PROJECT_ROOT, get_config
from data.export_kb import parse_frontmatter

logger = logging.getLogger(__name__)

KB_DIR = DATA_DIR / "kb"
SOP_MD_PATH = DATA_DIR / "policies" / "troubleshooting_sop.md"

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "about",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "can",
        "could",
        "customer",
        "did",
        "do",
        "does",
        "doing",
        "for",
        "from",
        "get",
        "got",
        "had",
        "has",
        "have",
        "help",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "me",
        "mean",
        "means",
        "my",
        "need",
        "of",
        "on",
        "or",
        "our",
        "please",
        "should",
        "so",
        "some",
        "tell",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "up",
        "us",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

LOCAL_MIN_SCORE = 0.28
VERTEX_MIN_SCORE = 0.56


@dataclass(frozen=True)
class MarkdownChunk:
    """One heading-delimited section from a KB or SOP markdown document."""

    chunk_id: str
    doc_id: str
    category: str
    fault_code: str | None
    title: str
    section: str
    version: str
    is_in_home_issue: bool
    content: str


@dataclass(frozen=True)
class RetrievedChunk:
    """Ranked retrieval result with citation metadata and excerpt."""

    chunk_id: str
    doc_id: str
    category: str
    fault_code: str | None
    title: str
    section: str
    score: float
    excerpt: str
    is_in_home_issue: bool


EmbedFn = Callable[
    [list[str], Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"]], list[list[float]]
]


def collect_source_files(
    kb_dir: Path = KB_DIR, sop_path: Path = SOP_MD_PATH
) -> list[Path]:
    """Return sorted list of KB and SOP markdown files to index."""
    files = sorted(kb_dir.glob("*.md"))
    if sop_path.exists():
        files.append(sop_path)
    return files


def compute_corpus_hash(files: list[Path]) -> str:
    """Compute a deterministic SHA-256 digest over source file names and contents."""
    hasher = hashlib.sha256()
    for path in files:
        hasher.update(path.name.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(path.read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest()


def chunk_markdown_document(raw_markdown: str, fallback_id: str) -> list[MarkdownChunk]:
    """Split a frontmatter-annotated markdown document into heading-level chunks."""
    meta, body = parse_frontmatter(raw_markdown)
    doc_id = meta.get("doc_id") or fallback_id
    category = meta.get("category") or "general"
    raw_fc = meta.get("fault_code", "")
    fault_code = None if raw_fc in {"", "null", "None"} else raw_fc
    title = meta.get("title") or fallback_id
    version = meta.get("version") or "1.0"
    is_in_home = meta.get("is_in_home_issue", "false").lower() == "true"

    h1 = ""
    h2 = ""
    h3 = ""
    current_lines: list[str] = []
    raw_sections: list[tuple[str, str]] = []

    def current_breadcrumb() -> str:
        parts = [p for p in (h1, h2, h3) if p]
        return " > ".join(parts) if parts else "Overview"

    def flush() -> None:
        text = "\n".join(current_lines).strip()
        current_lines.clear()
        if text:
            raw_sections.append((current_breadcrumb(), text))

    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# ") and not stripped.startswith("## "):
            flush()
            h1 = stripped[2:].strip()
            h2 = ""
            h3 = ""
        elif stripped.startswith("## ") and not stripped.startswith("### "):
            flush()
            h2 = stripped[3:].strip()
            h3 = ""
        elif stripped.startswith("### "):
            flush()
            h3 = stripped[4:].strip()
        else:
            current_lines.append(line)
    flush()

    chunks: list[MarkdownChunk] = []
    for idx, (section, content) in enumerate(raw_sections, start=1):
        chunks.append(
            MarkdownChunk(
                chunk_id=f"{doc_id}#{idx}",
                doc_id=doc_id,
                category=category,
                fault_code=fault_code,
                title=title,
                section=section,
                version=version,
                is_in_home_issue=is_in_home,
                content=content,
            )
        )
    return chunks


def load_all_chunks(
    kb_dir: Path = KB_DIR, sop_path: Path = SOP_MD_PATH
) -> tuple[list[MarkdownChunk], str]:
    """Load and chunk every KB and SOP markdown file and return `(chunks, hash)`."""
    files = collect_source_files(kb_dir=kb_dir, sop_path=sop_path)
    corpus_hash = compute_corpus_hash(files)
    all_chunks: list[MarkdownChunk] = []
    for src in files:
        raw = src.read_text(encoding="utf-8")
        all_chunks.extend(chunk_markdown_document(raw, fallback_id=src.stem))
    return all_chunks, corpus_hash


def _tokenize_query(query: str) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.finditer(query.lower()):
        tok = match.group(0).strip("_-")
        if not tok or len(tok) < 2 or tok in _STOPWORDS:
            continue
        # Split hyphenated/underscored identifiers (e.g. KB-001, SLOW_EVENING_SPEEDS)
        parts = [
            p for p in re.split(r"[_-]+", tok) if len(p) >= 2 and p not in _STOPWORDS
        ]
        for p in parts:
            if p not in seen:
                seen.add(p)
                tokens.append(p)
    return tokens


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _make_excerpt(content: str, max_chars: int = 420) -> str:
    compact = re.sub(r"\s+", " ", content).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3].rstrip() + "..."


class RunbookRetriever:
    """Persistent SQLite FTS5/BM25 and optional Vertex AI vector retriever."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        backend: Literal["local", "vertex_embeddings"] | None = None,
        kb_dir: Path = KB_DIR,
        sop_path: Path = SOP_MD_PATH,
        embedding_model: str | None = None,
        embedding_location: str | None = None,
        project_id: str | None = None,
        embed_fn: EmbedFn | None = None,
    ) -> None:
        cfg = get_config()
        resolved_db = (
            Path(db_path) if db_path is not None else Path(cfg.runbook_db_path)
        )
        if not resolved_db.is_absolute():
            resolved_db = PROJECT_ROOT / resolved_db
        self.db_path = resolved_db
        self.backend: Literal["local", "vertex_embeddings"] = (
            backend or cfg.runbook_rag_backend
        )
        self.kb_dir = kb_dir
        self.sop_path = sop_path
        self.embedding_model = embedding_model or cfg.embedding_model
        self.embedding_location = embedding_location or cfg.embedding_location
        self.project_id = (
            project_id if project_id is not None else cfg.google_cloud_project
        )
        self._embed_fn = embed_fn

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runbook_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS runbook_chunks (
                chunk_id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                category TEXT NOT NULL,
                fault_code TEXT,
                title TEXT NOT NULL,
                section TEXT NOT NULL,
                version TEXT NOT NULL,
                is_in_home_issue INTEGER NOT NULL,
                content TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS runbook_chunks_fts USING fts5(
                chunk_id UNINDEXED,
                doc_id,
                fault_code,
                title,
                section,
                content
            );

            CREATE TABLE IF NOT EXISTS runbook_embeddings (
                chunk_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                vector_json TEXT NOT NULL
            );
            """
        )

    def _embed_via_vertex(
        self,
        texts: list[str],
        task_type: Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"],
    ) -> list[list[float]]:
        if self._embed_fn is not None:
            return self._embed_fn(texts, task_type)

        from google import genai
        from google.genai import types

        client_kwargs: dict[str, Any] = {
            "vertexai": True,
            "location": self.embedding_location,
        }
        if self.project_id:
            client_kwargs["project"] = self.project_id
        client = genai.Client(**client_kwargs)

        vectors: list[list[float]] = []
        batch_size = 32
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            resp = client.models.embed_content(
                model=self.embedding_model,
                contents=batch,
                config=types.EmbedContentConfig(task_type=task_type),
            )
            for emb in resp.embeddings or []:
                vectors.append(list(emb.values or []))
        return vectors

    def ensure_indexed(self, *, force_rebuild: bool = False) -> int:
        """Build or refresh the SQLite FTS5 (and optional embedding) index if stale."""
        chunks, corpus_hash = load_all_chunks(
            kb_dir=self.kb_dir, sop_path=self.sop_path
        )
        with self._connect() as conn:
            self._init_schema(conn)
            row = conn.execute(
                "SELECT value FROM runbook_meta WHERE key = 'corpus_hash'"
            ).fetchone()
            stored_hash = row["value"] if row else None

            if force_rebuild or stored_hash != corpus_hash:
                conn.execute("DELETE FROM runbook_chunks")
                conn.execute("DELETE FROM runbook_chunks_fts")
                conn.execute("DELETE FROM runbook_embeddings")

                for ch in chunks:
                    conn.execute(
                        """
                        INSERT INTO runbook_chunks (
                            chunk_id, doc_id, category, fault_code, title,
                            section, version, is_in_home_issue, content
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ch.chunk_id,
                            ch.doc_id,
                            ch.category,
                            ch.fault_code,
                            ch.title,
                            ch.section,
                            ch.version,
                            1 if ch.is_in_home_issue else 0,
                            ch.content,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO runbook_chunks_fts (
                            chunk_id, doc_id, fault_code, title, section, content
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ch.chunk_id,
                            ch.doc_id,
                            ch.fault_code or "",
                            ch.title,
                            ch.section,
                            ch.content,
                        ),
                    )

                conn.execute(
                    "INSERT OR REPLACE INTO runbook_meta (key, value) VALUES ('corpus_hash', ?)",
                    (corpus_hash,),
                )
                conn.commit()

            if self.backend == "vertex_embeddings":
                emb_count = conn.execute(
                    "SELECT COUNT(*) AS n FROM runbook_embeddings WHERE model = ?",
                    (self.embedding_model,),
                ).fetchone()["n"]
                if force_rebuild or emb_count != len(chunks):
                    conn.execute("DELETE FROM runbook_embeddings")
                    doc_texts = [
                        f"{ch.doc_id} | {ch.title} | {ch.section}\n{ch.content}"
                        for ch in chunks
                    ]
                    vectors = self._embed_via_vertex(doc_texts, "RETRIEVAL_DOCUMENT")
                    for ch, vec in zip(chunks, vectors, strict=True):
                        conn.execute(
                            """
                            INSERT INTO runbook_embeddings (chunk_id, model, vector_json)
                            VALUES (?, ?, ?)
                            """,
                            (ch.chunk_id, self.embedding_model, json.dumps(vec)),
                        )
                    conn.commit()

        return len(chunks)

    def search(
        self,
        query: str,
        *,
        fault_code: str | None = None,
        top_k: int = 3,
        min_score: float | None = None,
    ) -> list[RetrievedChunk]:
        """Search indexed KB/SOP chunks and return ranked results above `min_score`."""
        cleaned_query = query.strip()
        if not cleaned_query:
            return []

        self.ensure_indexed(force_rebuild=False)
        norm_fc = fault_code.strip().upper() if fault_code else None

        if self.backend == "vertex_embeddings":
            threshold = VERTEX_MIN_SCORE if min_score is None else min_score
            return self._search_vertex(
                cleaned_query, fault_code=norm_fc, top_k=top_k, min_score=threshold
            )

        threshold = LOCAL_MIN_SCORE if min_score is None else min_score
        return self._search_local_fts(
            cleaned_query, fault_code=norm_fc, top_k=top_k, min_score=threshold
        )

    def _search_local_fts(
        self,
        query: str,
        *,
        fault_code: str | None,
        top_k: int,
        min_score: float,
    ) -> list[RetrievedChunk]:
        tokens = _tokenize_query(query)
        if not tokens and fault_code:
            tokens = _tokenize_query(fault_code)
        if not tokens:
            return []

        fts_expr = " OR ".join(f'"{tok}"' for tok in tokens)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    c.chunk_id,
                    c.doc_id,
                    c.category,
                    c.fault_code,
                    c.title,
                    c.section,
                    c.is_in_home_issue,
                    c.content,
                    bm25(runbook_chunks_fts, 4.0, 3.5, 2.5, 2.5, 1.0) AS raw_bm25
                FROM runbook_chunks_fts
                JOIN runbook_chunks AS c ON c.chunk_id = runbook_chunks_fts.chunk_id
                WHERE runbook_chunks_fts MATCH ?
                """,
                (fts_expr,),
            ).fetchall()

        if not rows:
            return []

        scored: list[RetrievedChunk] = []
        for row in rows:
            haystack = (
                f"{row['doc_id']} {row['fault_code'] or ''} {row['title']} "
                f"{row['section']} {row['content']}"
            ).lower()
            hay_tokens = set(_TOKEN_RE.findall(haystack))
            # Split compound tokens in haystack too so KB-001 / SLOW_EVENING_SPEEDS match
            expanded_hay: set[str] = set()
            for ht in hay_tokens:
                expanded_hay.add(ht)
                expanded_hay.update(re.split(r"[_-]+", ht))

            matched_terms = sum(1 for t in tokens if t in expanded_hay)
            coverage = matched_terms / len(tokens)
            if len(tokens) >= 4 and fault_code is None and coverage < 0.4:
                continue

            raw_pos = max(0.0, -float(row["raw_bm25"]))
            bm25_norm = raw_pos / (raw_pos + 6.0)
            combined = (bm25_norm * 0.62) + (coverage * 0.38)

            row_fc = row["fault_code"]
            if fault_code:
                if row_fc == fault_code:
                    combined = min(1.0, combined + 0.18)
                elif row_fc is not None and row_fc != fault_code:
                    combined *= 0.55

            score = round(min(1.0, combined), 4)
            if score < min_score:
                continue

            scored.append(
                RetrievedChunk(
                    chunk_id=row["chunk_id"],
                    doc_id=row["doc_id"],
                    category=row["category"],
                    fault_code=row_fc,
                    title=row["title"],
                    section=row["section"],
                    score=score,
                    excerpt=_make_excerpt(row["content"]),
                    is_in_home_issue=bool(row["is_in_home_issue"]),
                )
            )

        scored.sort(key=lambda item: (-item.score, item.chunk_id))
        return scored[: max(1, top_k)]

    def _search_vertex(
        self,
        query: str,
        *,
        fault_code: str | None,
        top_k: int,
        min_score: float,
    ) -> list[RetrievedChunk]:
        query_vecs = self._embed_via_vertex([query], "RETRIEVAL_QUERY")
        if not query_vecs or not query_vecs[0]:
            return []
        q_vec = query_vecs[0]

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    c.chunk_id,
                    c.doc_id,
                    c.category,
                    c.fault_code,
                    c.title,
                    c.section,
                    c.is_in_home_issue,
                    c.content,
                    e.vector_json
                FROM runbook_chunks AS c
                JOIN runbook_embeddings AS e ON e.chunk_id = c.chunk_id
                WHERE e.model = ?
                """,
                (self.embedding_model,),
            ).fetchall()

        scored: list[RetrievedChunk] = []
        for row in rows:
            doc_vec: list[float] = json.loads(row["vector_json"])
            sim = _cosine_similarity(q_vec, doc_vec)
            row_fc = row["fault_code"]
            if fault_code:
                if row_fc == fault_code:
                    sim = min(1.0, sim + 0.06)
                elif row_fc is not None and row_fc != fault_code:
                    sim *= 0.85

            score = round(max(0.0, min(1.0, sim)), 4)
            if score < min_score:
                continue

            scored.append(
                RetrievedChunk(
                    chunk_id=row["chunk_id"],
                    doc_id=row["doc_id"],
                    category=row["category"],
                    fault_code=row_fc,
                    title=row["title"],
                    section=row["section"],
                    score=score,
                    excerpt=_make_excerpt(row["content"]),
                    is_in_home_issue=bool(row["is_in_home_issue"]),
                )
            )

        scored.sort(key=lambda item: (-item.score, item.chunk_id))
        return scored[: max(1, top_k)]


@functools.lru_cache(maxsize=2)
def get_default_retriever() -> RunbookRetriever:
    """Return process-wide cached ``RunbookRetriever`` configured from ``app.config``."""
    return RunbookRetriever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build or rebuild the Nimbus Connect KB / Runbook RAG index."
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Force a full rebuild of the SQLite FTS5 (and configured vector) index.",
    )
    args = parser.parse_args(argv)

    retriever = get_default_retriever()
    count = retriever.ensure_indexed(force_rebuild=args.rebuild)
    sys.stdout.write(
        f"Indexed {count} KB/SOP chunks into {retriever.db_path} "
        f"(backend={retriever.backend}).\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
