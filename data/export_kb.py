"""Export Nimbus Connect KB and SOP markdown documents to `.html` and `.txt`.

Uses Python's standard library only so it runs offline in any environment.
Outputs clean `.html` and `.txt` files into `.local/kb_export/` (gitignored)
ready for direct upload to Cloud Storage backing a Google Cloud CX Agent Studio /
Vertex AI Search unstructured Data Store (which ingests HTML, TXT, PDF, and CSV).

Usage:
    uv run python data/export_kb.py
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KB_DIR = PROJECT_ROOT / "data" / "kb"
SOP_PATH = PROJECT_ROOT / "data" / "policies" / "troubleshooting_sop.md"
DEFAULT_OUT_DIR = PROJECT_ROOT / ".local" / "kb_export"

_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")


def parse_frontmatter(raw_markdown: str) -> tuple[dict[str, str], str]:
    """Parse simple YAML frontmatter key-value pairs and return `(meta, body)`."""
    text = raw_markdown.lstrip("\ufeff")
    if not text.startswith("---\n"):
        return {}, text
    end_idx = text.find("\n---\n", 4)
    if end_idx == -1:
        return {}, text
    header = text[4:end_idx]
    body = text[end_idx + 5 :].lstrip("\n")
    meta: dict[str, str] = {}
    for line in header.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        cleaned = val.strip().strip('"').strip("'")
        meta[key.strip()] = cleaned
    return meta, body


def _format_inline_html(text: str) -> str:
    escaped = html.escape(text)
    escaped = _INLINE_CODE_RE.sub(r"<code>\1</code>", escaped)
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC_RE.sub(r"<em>\1</em>", escaped)
    return escaped


def _strip_inline_md(text: str) -> str:
    cleaned = _INLINE_CODE_RE.sub(r"\1", text)
    cleaned = _BOLD_RE.sub(r"\1", cleaned)
    cleaned = _ITALIC_RE.sub(r"\1", cleaned)
    return cleaned


def markdown_to_html(meta: dict[str, str], body: str, fallback_title: str) -> str:
    """Convert structured KB markdown into a self-contained semantic HTML5 document."""
    title = meta.get("title") or fallback_title
    doc_id = meta.get("doc_id", "")

    out: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '  <meta charset="utf-8" />',
        f"  <title>{html.escape(doc_id + ' — ' + title if doc_id else title)}</title>",
        "  <style>",
        "    body { font-family: system-ui, sans-serif; max-width: 880px; margin: 2rem auto; line-height: 1.55; padding: 0 1rem; }",
        "    table { border-collapse: collapse; width: 100%; margin: 1rem 0; }",
        "    th, td { border: 1px solid #ccc; padding: 0.5rem; text-align: left; vertical-align: top; }",
        "    code { background: #f4f4f6; padding: 0.1rem 0.3rem; border-radius: 3px; }",
        "    .meta { background: #f8f9fb; border: 1px solid #e1e4e8; padding: 0.75rem 1rem; margin-bottom: 1.5rem; }",
        "  </style>",
        "</head>",
        "<body>",
        f"  <h1>{html.escape(title)}</h1>",
    ]

    if meta:
        out.append('  <div class="meta">')
        for k, v in meta.items():
            out.append(
                f"    <div><strong>{html.escape(k)}:</strong> {html.escape(v)}</div>"
            )
        out.append("  </div>")

    in_ul = False
    in_ol = False
    table_rows: list[list[str]] = []

    def close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("  </ul>")
            in_ul = False
        if in_ol:
            out.append("  </ol>")
            in_ol = False

    def flush_table() -> None:
        nonlocal table_rows
        if not table_rows:
            return
        out.append("  <table>")
        header = table_rows[0]
        out.append("    <thead><tr>")
        for cell in header:
            out.append(f"      <th>{_format_inline_html(cell)}</th>")
        out.append("    </tr></thead>")
        out.append("    <tbody>")
        for row in table_rows[1:]:
            if all(
                set(c.replace("-", "").replace(":", "").strip()) == set() for c in row
            ):
                continue
            out.append("      <tr>")
            for cell in row:
                out.append(f"        <td>{_format_inline_html(cell)}</td>")
            out.append("      </tr>")
        out.append("    </tbody>")
        out.append("  </table>")
        table_rows = []

    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            close_lists()
            flush_table()
            continue

        if stripped.startswith("|") and stripped.endswith("|"):
            close_lists()
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            table_rows.append(cells)
            continue
        flush_table()

        if stripped.startswith("### "):
            close_lists()
            out.append(f"  <h3>{_format_inline_html(stripped[4:])}</h3>")
        elif stripped.startswith("## "):
            close_lists()
            out.append(f"  <h2>{_format_inline_html(stripped[3:])}</h2>")
        elif stripped.startswith("# "):
            close_lists()
            out.append(f"  <h2>{_format_inline_html(stripped[2:])}</h2>")
        elif stripped.startswith("- "):
            if in_ol:
                out.append("  </ol>")
                in_ol = False
            if not in_ul:
                out.append("  <ul>")
                in_ul = True
            out.append(f"    <li>{_format_inline_html(stripped[2:])}</li>")
        elif re.match(r"^\d+\.\s+", stripped):
            if in_ul:
                out.append("  </ul>")
                in_ul = False
            if not in_ol:
                out.append("  <ol>")
                in_ol = True
            item_text = re.sub(r"^\d+\.\s+", "", stripped)
            out.append(f"    <li>{_format_inline_html(item_text)}</li>")
        else:
            close_lists()
            out.append(f"  <p>{_format_inline_html(stripped)}</p>")

    close_lists()
    flush_table()
    out.extend(["</body>", "</html>", ""])
    return "\n".join(out)


def markdown_to_txt(meta: dict[str, str], body: str, fallback_title: str) -> str:
    """Convert structured KB markdown into clean plain text with metadata header."""
    title = meta.get("title") or fallback_title
    lines: list[str] = [title, "=" * len(title)]
    if meta:
        for k, v in meta.items():
            lines.append(f"{k}: {v}")
        lines.append("")

    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            lines.append("")
            lines.append(_strip_inline_md(heading).upper())
            lines.append("-" * len(_strip_inline_md(heading)))
        elif stripped.startswith("|") and stripped.endswith("|"):
            cells = [
                _strip_inline_md(c.strip()) for c in stripped.strip("|").split("|")
            ]
            if all(
                set(c.replace("-", "").replace(":", "").strip()) == set() for c in cells
            ):
                continue
            lines.append(" | ".join(cells))
        else:
            lines.append(_strip_inline_md(raw_line))

    return "\n".join(lines).rstrip() + "\n"


def export_all(out_dir: Path = DEFAULT_OUT_DIR) -> list[Path]:
    """Export all `data/kb/*.md` and `troubleshooting_sop.md` to `.html` and `.txt`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    sources = sorted(KB_DIR.glob("*.md"))
    if SOP_PATH.exists():
        sources.append(SOP_PATH)

    written: list[Path] = []
    for src in sources:
        raw = src.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw)
        stem = src.stem

        html_path = out_dir / f"{stem}.html"
        txt_path = out_dir / f"{stem}.txt"

        html_path.write_text(markdown_to_html(meta, body, stem), encoding="utf-8")
        txt_path.write_text(markdown_to_txt(meta, body, stem), encoding="utf-8")
        written.extend([html_path, txt_path])

    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export Nimbus Connect KB markdown files as HTML and TXT."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Destination directory (default: .local/kb_export).",
    )
    args = parser.parse_args(argv)
    written = export_all(args.out_dir)
    sys.stdout.write(
        f"Exported {len(written) // 2} KB/SOP documents ({len(written)} HTML/TXT files) "
        f"to {args.out_dir}.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
