# Nimbus Connect Guardian

A live-chat residential broadband support agent for a fictional ISP (**Nimbus Connect**), built with **Google Agent Development Kit (ADK)** for Python and scaffolded with **`google-agents-cli` (`agents-cli`)**.

## Problem & Solution

**Problem:** A typical support agent fixes the ticket in front of them and learns nothing, so every subsequent contact starts from zero and any commercial offer made afterwards is generic or poorly timed (such as pitching an upgrade while a customer's broadband is down).

**Solution:** **Nimbus Connect Guardian** resolves connectivity issues with a warm, empathetic, progressive-disclosure conversational style backed by a deterministic synthetic network-status table, a grounded troubleshooting Knowledge Base (RAG), and code-enforced Standard Operating Procedures (`SOP-R1`..`SOP-R6`). As the conversation unfolds, Guardian captures durable customer usage facts through a two-speed memory layer (with PII scrubbed before logging or persistence) and hands that context to a separate offers specialist **only** when the service state is clear and marketing consent is active — enforcing an explicit two-step **customer confirmation** Human-in-the-Loop gate before committing any engineer visit or non-zero-cost offer.

All customers, postcode areas (`NC-01`..`NC-30`), router telemetry (`Nimbus Hub 4`, `Nimbus Fibre ONT`), runbooks, and offers are **100% synthetic and fictional**.

---

## Architecture

```mermaid
flowchart LR
    User["Guardian — Live Demo & Context Inspector<br/>(127.0.0.1:8080 · SSE + 3 Panes)"] --> Coord["Coordinator: nimbus_guardian<br/>(gemini-3.1-pro-preview · Zero Domain Tools)"]
    Coord -->|AgentTool| Support["support_agent<br/>(gemini-3.8-flash)"]
    Coord -->|AgentTool behind<br/>service_state_gate| Gate{"Service-State Gate<br/>(PROTECTION vs COMMERCIAL)"}
    Gate -->|COMMERCIAL MODE| Offers["offers_agent<br/>(gemini-3.8-flash)"]
    Gate -->|PROTECTION MODE| Blocked["blocked_by_policy<br/>(JSON audit log)"]

    Support --> NetTools["Network, Router, SOP,<br/>Service Rescue & 2-Step Confirmation Tools"]
    Support --> KB["Runbook RAG Retriever<br/>(SQLite FTS5 BM25 / Vertex Embeddings)"]
    Support --> SyncMem["Working Context<br/>(ADK Session State · Sync)"]

    Offers --> SyncMem
    Offers --> OfferTools["Offer Ranking, 1-Question Gap &<br/>2-Step Customer Confirmation Tools"]

    Coord --> SelfEval["Self-Eval Guardrail<br/>(No Invented ETAs / Offer Leaks / PII)"]
    Coord -.->|Async Task| Extractor["Background Fact Extractor<br/>(gemini-3.8-flash · PII Scrubbed)"]
    Extractor --> Durable["Durable Profile Store<br/>(SQLite local / Firestore GCP)"]
    Durable --> Offers
    Durable --> User

    Coord --> Obs["ObservabilityPlugin + OTel<br/>(Paired tool_intent/outcome + Cloud Trace)"]
```

### Key Design Decisions

- **Tool-free coordinator (`app/agent.py`):** `nimbus_guardian` (`COORDINATOR_MODEL=gemini-3.1-pro-preview`) holds **zero domain, read, or write tools** — only bounded `AgentTool` delegation handles to `support_agent` and `offers_agent`. Specialists return dense, cited findings; the coordinator writes every customer-facing reply in warm, plain language without leaking internal IDs (`incident_id`, raw fault codes, `SOP-R*`, or `KB-*`).
- **Two-speed memory & persistent sessions:**
  - **Synchronous working context (`app/memory/working_context.py`):** `record_context_fact` writes validated, PII-scrubbed facts directly into ADK session state so they are visible later in the same turn (and win on conflict).
  - **Durable profile store (`app/memory/profile_store.py`):** Pluggable `SqliteProfileStore` (local default at `.local/guardian.db`, lazily seeded from `data/customers.json`) and `FirestoreProfileStore` (`PROFILE_STORE_BACKEND=firestore` in GCP), written asynchronously by `app/memory/extractor.py` (`asyncio.create_task`, `EXTRACTOR_MODEL=gemini-3.8-flash`).
  - **Persistent ADK sessions & compaction:** `DatabaseSessionService` (`SESSION_DB_URL=sqlite+aiosqlite:///.local/sessions.db`) plus ADK `EventsCompactionConfig` (`app/plugins/compaction.py`).
- **Grounded Troubleshooting KB (RAG) & Code-Enforced SOP (`SOP-R1`..`SOP-R6`):**
  - Substantive guides (`KB-001`..`KB-003`, `RB-001`..`RB-006`, `SOP-001`) indexed by heading in `app/knowledge/runbook_retriever.py` with pluggable backends: `local` (stdlib SQLite FTS5/BM25, zero ML dependencies) and `vertex_embeddings` (`gemini-embedding-001`).
  - `make export-kb` exports all 10 markdown documents into `.local/kb_export/` as clean `.html` and `.txt` files ready for direct upload to Cloud Storage backing a Google Cloud CX Agent Studio unstructured Data Store.
  - `app/plugins/troubleshooting_sop.py` deterministically enforces `SOP-R1` (outage first), `SOP-R2` (`safe_to_remediate=false` engineering lock), `SOP-R3` (router telemetry), `SOP-R4` (soft restart before factory reset + firmware-update lock), `SOP-R5` (`WIFI_DEAD_ZONES` in-home boundary), and `SOP-R6` (engineer booking prerequisites).
- **Protection Mode vs. Commercial Mode & Rule A Service Rescue:**
  - `app/plugins/service_state_gate.py` blocks `offers_agent` in code during open faults, session faults, customer frustration, or `marketing_consent=false`.
  - Free temporary continuity loaners (`request_service_recovery("temp_4g_backup_hub")`, *Nimbus 4G Backup Mini-Hub*, £0.00) live on `support_agent`, are authorized directly by the agent once the customer says yes, and remain permitted during `PROTECTION MODE` without requiring marketing consent.
  - The right-hand **Potential offers** pane previews matched commercial opportunities in real time (held during `PROTECTION MODE`, eligible in `COMMERCIAL MODE`) without ever injecting them into the customer-facing LLM prompt while `PROTECTION MODE` is active.
- **Human-in-the-Loop (Two-Step Customer Confirmation Gate):**
  - High-stakes actions — **engineer bookings** (`request_engineer_booking`) and **offers with `requires_approval=true` or `monthly_cost_gbp != 0`** (including negative-cost discounts like `contract_renewal` at `-£3.00/mo`) — are protected by a code-enforced two-step customer-confirmation gate:
    1. **Step 1 (Stage):** Calling `request_engineer_booking` or `request_offer_approval` creates a `PendingConfirmationRecord` with a `confirmation_id` and `created_turn_seq`, returning `status="awaiting_customer_confirmation"` without committing the action.
    2. **Step 2 (Commit or Cancel):** Calling `confirm_pending_action(confirmation_id, confirmed)` (on a subsequent customer turn after an explicit "yes"/"no") or `POST /confirmations/{confirmation_id}` (via the inline **Confirm / Cancel** buttons in chat or on the Potential offers card) commits or declines the action. Calling `confirm_pending_action` in the **same turn** as Step 1 is rejected in code with `status="same_turn_blocked"`.
  - Free zero-cost add-ons with `requires_approval=false` (`family_filter`) and free temporary Service Rescue (`temp_4g_backup_hub`, £0.00) ask the customer naturally and authorize directly once the customer agrees.
- **Observability & PII Redaction:** `app/plugins/redaction.py` scrubs phones, emails, full UK postcodes, and `NC-nnnnnn` account IDs (preserving `NC-01`..`NC-30` area codes) before logging or persistence, with an optional Cloud DLP pass (`ENABLE_CLOUD_DLP=true`). `app/observability/logging_config.py` emits structured JSON with HMAC-SHA256 `customer_id_hash` and paired `tool_intent`/`tool_outcome` records sharing a `tool_invocation_id`, alongside OpenTelemetry spans in `app/observability/tracing.py`.

---

## Quick Start (Fresh Clone — No Cloud Credentials Needed)

Prerequisites: Python 3.11–3.13 and [`uv`](https://docs.astral.sh/uv/getting-started/installation/).

```bash
git clone <your-repo-url>
cd nimbus-guardian

# Install dependencies and run the full offline verification suite (zero cloud credentials)
make install
make generate-data CHECK=1
make export-kb
make index-runbooks
make lint
make test
```

---

## Running Locally Against Vertex AI

1. Copy `.env.example` to `.env` (gitignored) and set `GOOGLE_CLOUD_PROJECT`:
   ```bash
   cp .env.example .env
   ```
   *(The `agents-cli` scaffold uses `GOOGLE_GENAI_USE_ENTERPRISE=true` with `GOOGLE_CLOUD_LOCATION=global` for Gemini 3 models, and `EMBEDDING_LOCATION=us-central1` for `gemini-embedding-001`.)*
2. Authenticate locally with Application Default Credentials (never create or download service account JSON keys):
   ```bash
   gcloud auth application-default login
   ```
3. Run the 3-pane local demo & context inspector (bound strictly to `127.0.0.1`):
   ```bash
   ENABLE_DEMO_DEBUG_ROUTES=true uv run uvicorn app.ui.server:app --host 127.0.0.1 --port 8080
   ```
   Open `http://127.0.0.1:8080/?customer=NC-100004` in your browser.
4. Run live evaluations against Vertex AI:
   ```bash
   make test-live
   ```

---

## `google-agents-cli` (`agents-cli`) & Infrastructure as Code

This project was scaffolded with `google-agents-cli` (`adk_python`, Cloud Run target):

```bash
uvx google-agents-cli setup
agents-cli create nimbus-guardian -a adk_python -d cloud_run
agents-cli install
agents-cli playground
agents-cli run "Customer NC-100004 (NC-15): My broadband is completely dead."
agents-cli deploy
```

### Terraform (`deployment/terraform/`)

`deployment/terraform/` provisions:
- Required Google Cloud APIs (`aiplatform`, `run`, `firestore`, `secretmanager`, `cloudtrace`, `logging`, `artifactregistry`)
- A dedicated least-privilege runtime service account (no `roles/editor`, no `roles/owner`, no JSON keys)
- Firestore Native mode durable profile database
- Secret Manager secret resource (`guardian-log-hash-salt`) with `roles/secretmanager.secretAccessor` (secret version populated out-of-band)
- Authenticated Cloud Run v2 service (no unauthenticated public `allUsers` binding)

```bash
cd deployment/terraform
cp terraform.tfvars.example terraform.tfvars   # gitignored
terraform init -backend=false
terraform fmt -check && terraform validate
```

CI/CD workflows live in `.github/workflows/ci.yaml` (lint, deterministic data check, offline 31-case eval suite, Terraform validate) and `.github/workflows/deploy.yaml` (Workload Identity Federation deploy to Cloud Run).

---

## Deliberate Scope Boundaries

- **No live billing, provisioning, or network mutations:** All line remediations are proposal-only; engineer visits and non-zero-cost offers require explicit two-step customer confirmation before recording against the synthetic local/Firestore state.
- **Strictly synthetic telemetry:** All 50 accounts, 30 postcode areas, 300 appointment slots, and Nimbus Hub 4 / Fibre ONT readings are generated deterministically by `data/generate_synthetic_data.py`.
- **Local-only demo console:** The Live Demo & Context Inspector binds to `127.0.0.1` locally; cloud deployment uses authenticated Cloud Run ingress behind IAM / Identity-Aware Proxy.
