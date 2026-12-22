"""Tests for Nimbus Connect KB chunking, HTML/TXT export, FTS5 BM25, and Vertex RAG."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from app.knowledge.runbook_retriever import (
    KB_DIR,
    SOP_MD_PATH,
    RunbookRetriever,
    collect_source_files,
    load_all_chunks,
)
from app.tools.network_tools import (
    match_symptom_to_runbook,
    propose_line_remediation,
    search_troubleshooting_kb,
)
from app.tools.schemas import (
    FAULT_CODES,
    KbSearchResult,
    RemediationProposal,
    RunbookMatch,
)
from data.export_kb import export_all, parse_frontmatter

EXPECTED_RUNBOOK_BY_FAULT: dict[str, str] = {
    "INTERMITTENT_DROPOUT": "RB-001",
    "SLOW_EVENING_SPEEDS": "RB-002",
    "TOTAL_LOSS_OF_SERVICE": "RB-003",
    "WIFI_DEAD_ZONES": "RB-004",
    "HIGH_LATENCY": "RB-005",
    "LINE_NOISE": "RB-006",
}


def test_kb_frontmatter_and_heading_chunking() -> None:
    """Every KB/SOP markdown file has complete YAML frontmatter and substantive chunks."""
    files = collect_source_files(kb_dir=KB_DIR, sop_path=SOP_MD_PATH)
    assert len(files) == 10  # KB-001..003 + RB-001..006 + SOP-001

    doc_ids: set[str] = set()
    for src in files:
        meta, body = parse_frontmatter(src.read_text(encoding="utf-8"))
        for required_key in (
            "doc_id",
            "category",
            "fault_code",
            "title",
            "version",
            "is_in_home_issue",
        ):
            assert required_key in meta, (
                f"Missing frontmatter {required_key} in {src.name}"
            )
        assert len(body) >= 1200, f"{src.name} looks like a stub ({len(body)} chars)"
        doc_ids.add(meta["doc_id"])

    assert doc_ids == {
        "KB-001",
        "KB-002",
        "KB-003",
        "RB-001",
        "RB-002",
        "RB-003",
        "RB-004",
        "RB-005",
        "RB-006",
        "SOP-001",
    }

    chunks, corpus_hash = load_all_chunks()
    assert len(corpus_hash) == 64
    assert len(chunks) >= 45
    # RB-004 is marked in-home; all other runbooks are line-side
    rb004_chunks = [c for c in chunks if c.doc_id == "RB-004"]
    assert rb004_chunks and all(c.is_in_home_issue is True for c in rb004_chunks)


def test_export_kb_html_and_txt(tmp_path: Path) -> None:
    """`export_all` writes 10 clean `.html` and 10 `.txt` files for GCS Data Store upload."""
    written = export_all(tmp_path)
    assert len(written) == 20
    html_files = sorted(tmp_path.glob("*.html"))
    txt_files = sorted(tmp_path.glob("*.txt"))
    assert len(html_files) == 10
    assert len(txt_files) == 10

    kb001_html = (tmp_path / "KB-001-identify-router-vs-line-problem.html").read_text(
        encoding="utf-8"
    )
    assert "<!DOCTYPE html>" in kb001_html
    assert "<table>" in kb001_html
    assert "Nimbus Hub 4" in kb001_html
    assert "Nimbus Fibre ONT" in kb001_html
    assert "flashing_white" in kb001_html

    kb002_txt = (tmp_path / "KB-002-router-restart-and-factory-reset.txt").read_text(
        encoding="utf-8"
    )
    assert "doc_id: KB-002" in kb002_txt
    assert "rear rating sticker" in kb002_txt


def test_local_fts5_retrieval_all_faults_led_reset_and_fallback(tmp_path: Path) -> None:
    """Verify SQLite FTS5 BM25 retrieval across all 6 fault codes, LEDs, resets, and fallback."""
    retriever = RunbookRetriever(db_path=tmp_path / "test_runbooks.db", backend="local")
    count = retriever.ensure_indexed(force_rebuild=True)
    assert count >= 45

    # All 6 fault codes retrieve their dedicated RB-00x runbook
    queries_by_fault = {
        "INTERMITTENT_DROPOUT": "connection drops out several times a day and resyncs",
        "SLOW_EVENING_SPEEDS": "slow broadband speeds every evening around 20:00 peak hours",
        "TOTAL_LOSS_OF_SERVICE": "total loss of broadband service red LOS optical alarm",
        "WIFI_DEAD_ZONES": "weak Wi-Fi signal dead zones in upstairs rooms next to router fine",
        "HIGH_LATENCY": "high latency ping spikes jitter packet loss fast-path framing",
        "LINE_NOISE": "audible crackling line noise high CRC FEC error counters dropwire",
    }
    for fcode in FAULT_CODES:
        hits = retriever.search(queries_by_fault[fcode], fault_code=fcode, top_k=3)
        assert hits, f"Expected hits for {fcode}"
        top_doc_ids = {h.doc_id for h in hits}
        assert EXPECTED_RUNBOOK_BY_FAULT[fcode] in top_doc_ids

    # LED status lookup -> KB-001
    led_hits = retriever.search(
        "Nimbus Hub 4 flashing white Power LED and Fibre ONT solid red LOS light",
        top_k=3,
    )
    assert any(h.doc_id == "KB-001" for h in led_hits)

    # Factory reset warning lookup -> KB-002
    reset_hits = retriever.search(
        "10-second recessed pinhole factory reset custom Wi-Fi SSID password wiped sticker",
        top_k=3,
    )
    assert reset_hits[0].doc_id == "KB-002"
    assert "Wi-Fi" in reset_hits[0].excerpt or "sticker" in reset_hits[0].excerpt

    # Engineer visit AM/PM windows & prep checklist -> KB-003
    eng_hits = retriever.search(
        "engineer appointment AM 08:00 13:00 PM 18:00 adult 18 present prep checklist",
        top_k=3,
    )
    assert any(h.doc_id == "KB-003" for h in eng_hits)

    # Unrelated queries return empty / status='no_relevant_doc' with recovery_hint
    assert retriever.search("sourdough bread fermentation temperature") == []
    assert retriever.search("nuclear submarine reactor turbine power plant") == []

    tool_miss = KbSearchResult.model_validate(
        search_troubleshooting_kb("medieval castle siege trebuchet counterweight")
    )
    assert tool_miss.status == "no_relevant_doc"
    assert tool_miss.citations == []
    assert tool_miss.recovery_hint is not None

    tool_hit = KbSearchResult.model_validate(
        search_troubleshooting_kb("Nimbus Hub 4 LED status table flashing white")
    )
    assert tool_hit.status == "ok"
    assert any(c.doc_id == "KB-001" for c in tool_hit.citations)


def test_runbook_and_remediation_tools_attach_grounded_citations() -> None:
    """`match_symptom_to_runbook` and `propose_line_remediation` return RB-00x citations."""
    match = RunbookMatch.model_validate(
        match_symptom_to_runbook(
            "Complete loss of internet with broadband solid red and red LOS light."
        )
    )
    assert match.matched is True
    assert match.fault_code == "TOTAL_LOSS_OF_SERVICE"
    assert any(c.doc_id == "RB-003" for c in match.citations)

    proposal = RemediationProposal.model_validate(
        propose_line_remediation("NC-100001", "SLOW_EVENING_SPEEDS")
    )
    assert proposal.status == "proposed"
    assert proposal.rule_id == "SOP-R5"
    assert any(c.doc_id == "RB-002" for c in proposal.citations)


def test_vertex_embeddings_backend_offline_with_injected_embedder(
    tmp_path: Path,
) -> None:
    """Verify vector persistence and cosine ranking offline via injected `embed_fn`."""

    def fake_embed(
        texts: list[str],
        task_type: Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"],
    ) -> list[list[float]]:
        del task_type
        vecs: list[list[float]] = []
        for t in texts:
            low = t.lower()
            vecs.append(
                [
                    1.0 if "flashing_white" in low or "flashing white" in low else 0.05,
                    1.0 if "pinhole" in low or "rear rating sticker" in low else 0.05,
                    1.0 if "08:00" in low or "18+" in low else 0.05,
                    0.1,
                ]
            )
        return vecs

    retriever = RunbookRetriever(
        db_path=tmp_path / "vec_offline.db",
        backend="vertex_embeddings",
        embed_fn=fake_embed,
    )
    retriever.ensure_indexed(force_rebuild=True)

    hits = retriever.search("What does flashing white mean?", top_k=2)
    assert hits
    assert hits[0].doc_id in {"KB-001", "KB-002", "SOP-001"}


@pytest.mark.live
def test_vertex_embeddings_live_retrieval(tmp_path: Path) -> None:
    """Live Vertex AI `gemini-embedding-001` indexing, cosine retrieval, and fallback."""
    retriever = RunbookRetriever(
        db_path=tmp_path / "vec_live.db",
        backend="vertex_embeddings",
    )
    indexed = retriever.ensure_indexed(force_rebuild=True)
    assert indexed >= 45

    led_hits = retriever.search(
        "What does a flashing white power light and red LOS light on the Nimbus ONT mean?",
        top_k=3,
    )
    assert led_hits
    assert any(h.doc_id == "KB-001" for h in led_hits)

    dead_hits = retriever.search(
        "Complete loss of service with flashing red ONT LOS light in an operational area",
        fault_code="TOTAL_LOSS_OF_SERVICE",
        top_k=3,
    )
    assert dead_hits
    assert any(h.doc_id in {"RB-003", "KB-001"} for h in dead_hits)

    unrelated = retriever.search(
        "How to bake chocolate macarons with almond flour at high altitude",
        top_k=3,
        min_score=0.68,
    )
    assert unrelated == []
