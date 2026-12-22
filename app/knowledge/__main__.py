"""CLI entrypoint for `python -m app.knowledge --rebuild`."""

from app.knowledge.runbook_retriever import main

if __name__ == "__main__":
    raise SystemExit(main())
