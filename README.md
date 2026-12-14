# Meridian P2P Compliance

Procure-to-Pay (P2P) invoice auditing sits awkwardly between two different computing problems. On the intake side, vendor documents are messy: scanned PDFs lose their text layer, mobile receipts arrive as tilted PNGs, and third-party billing prose swaps standard field names for synonyms like "Voucher Ref" or "Urgent Dock Handling Uplift." Pure deterministic parsers break on that variance. On the validation side, financial arithmetic has zero tolerance for approximation. An LLM estimating three-way PO matching math, cumulative rebate tiers, or duplicate blocking will eventually round wrong or succumb to prompt injection.

Meridian separates those two concerns explicitly. Probabilistic models (`subq-savant-1.4` text, multimodal Vision, and a scoped two-agent CrewAI `ComplianceCrew`) only handle semantic parsing and synthesis behind strict JSON Schemas. All currency math (`Decimal` integer cents), contract enforcement, prompt-injection gating, and workflow routing run in deterministic Python backed by Neon Serverless Postgres.

**Live Deployment (Vercel Services):** [https://meridian-p2p-compliance.vercel.app](https://meridian-p2p-compliance.vercel.app) *(protected by team Vercel Authentication by default; inspectable directly via `vercel curl` when signed in)*

---

## System architecture

```mermaid
flowchart TD
    UI["Next.js 15 Workbench (/, /approvals, /vendors)"] -->|"Multipart PDF/Image or Sample Run"| API["FastAPI Backend (routes.py)"]
    API -->|"SHA-256 + Magic Bytes"| PARSE["pdfplumber & pypdfium2 (pdf_parser.py)"]
    PARSE -->|"Digital Text Layer"| TEXT_LLM["SubQ Savant Text (strict json_schema)"]
    PARSE -->|"Sparse Text (<60 chars) or Image"| VISION_LLM["SubQ Savant Vision (image_url + json_schema)"]
    TEXT_LLM -->|"Incomplete / Subtotal Mismatch"| VISION_LLM
    TEXT_LLM --> GUARD["Pre/Post Prompt-Injection Scanner & Stutter Retry"]
    VISION_LLM --> GUARD
    GUARD --> MATCH["Deterministic 3-Way Match & Decimal Rebate Math (policy.py)"]
    MATCH --> CREW["Scoped ComplianceCrew (contract_auditor -> controller_briefer)"]
    CREW --> GATE{"Deterministic Policy Gate (evaluate_policy_gate)"}
    GATE -->|"hard_reject (SEC-01, Duplicate, Expired MSA)"| REJECT["Rejected + AuditLog (SHA-256)"]
    GATE -->|"auto_approve (Clean & Within Limit)"| APPROVE["Auto-Approved + YTD Spend Update"]
    GATE -->|"needs_human_review (Leakage or Over Limit)"| HITL["HumanFeedbackPending -> Neon (flow_states + pending_feedback)"]
    HITL -->|"Async Controller Decision"| RESUME["Flow.from_pending() -> resume_async()"]
    RESUME --> FINAL["Approved / Disputed / Rejected + AuditLog"]
```

---

## Agent and flow architecture

A common trap in enterprise agent engineering is letting a ReAct loop choose its own control-flow transitions. In financial accounting, routing decisions need to be deterministic, replayable, and easy to audit after the fact.

The outer workflow in `backend/src/p2p_flow/flow/p2p_flow.py` (`P2PComplianceFlow`) is an explicit finite-state flow built with CrewAI's `@start`, `@listen`, `@router`, `@persist`, and `@human_feedback` decorators. Python determines every branch transition; agents never invent new workflow edges.

Inside `audit_and_gate`, `ComplianceCrew` (`backend/src/p2p_flow/crews/compliance_crew.py`) runs a sequential two-agent topology (`Process.sequential`) with split reasoning budgets:

| Agent | Reasoning Effort | Scoped Role |
| :--- | :--- | :--- |
| `contract_auditor` | `low` | Calls read-only domain tools (`fetch_vendor_contract_terms`, `calculate_contract_rebate_impact`) to verify MSA clauses against deterministic match variances. |
| `controller_briefer` | `high` | Compiles contract citations and dollar exposure into a strict Pydantic `ComplianceAuditReport` via `output_pydantic`. |

Blocking an HTTP worker while a controller reviews an exception fails in serverless environments. When `evaluate_policy_gate` returns `"needs_human_review"`, `@human_feedback` triggers `PostgresApprovalQueueProvider` (`backend/src/p2p_flow/flow/feedback_provider.py`), raising CrewAI `HumanFeedbackPending`. `NeonFlowPersistence` checkpoints both serialized `P2PFlowState` (`flow_states`) and `PendingFeedbackContext` (`pending_feedback`) to Neon Postgres and releases the request. A later controller decision on `/approvals` calls `POST /api/approvals/{flow_id}/decide`, reconstructs the flow via `P2PComplianceFlow.from_pending()`, and finishes execution with `await flow.resume_async(decision)`.

---

## Guardrails and LLM failure-mode engineering

### Control-plane and data-plane isolation (`SEC-01`)

`detect_prompt_injection` (`backend/src/p2p_flow/llm/subq_factory.py`) scans raw PDF text before extraction for role-impersonation, system-override, and forced-approval phrases, then runs a second pass over Vision-extracted `notes` and line descriptions so payloads baked inside raster images cannot slip past. Even if an upstream model recommendation is tricked into returning `"auto_approve"`, `evaluate_policy_gate` runs outside LLM control and forces `"hard_reject"`.

### Deterministic arithmetic and finding reconciliation

Every line multiplication, three-way check against `PurchaseOrder` and `GoodsReceipt`, surcharge match, and cumulative YTD tier rebate (`compute_applicable_rebate_bps`) executes in Python `Decimal` integer cents (`backend/src/p2p_flow/flow/policy.py`). `_reconcile_findings` (`p2p_flow.py`) keeps deterministic findings canonical and strips LLM synonym duplicates or zero-dollar entries before reporting `leakage_cents`.

### Strict schemas, reasoning budgets, and stutter retries

Reasoning models consume output tokens during internal chain-of-thought. Since SubQ Savant shares `max_tokens` across reasoning and final text, `DEFAULT_SUBQ_MAX_TOKENS` is set to `24000` so long reasoning chains do not truncate structured JSON. `sanitize_json_schema_for_subq` recursively enforces `additionalProperties: false`, exhaustive `required` arrays, and bare `$ref` nodes across Pydantic definitions. When multi-line tables trigger autoregressive row repetition, `_has_duplicate_row_stutter` spots repeated line signatures diverging from printed subtotals and triggers one corrective retry (`_extract_with_stutter_retry`).

### Multimodal fallback and synonym grounding

`parse_invoice_document` checks real file headers via magic bytes (`detect_upload_media_type`) and routes sparse PDFs (`compact_text_len < 60`) or uploaded images (`.png`, `.jpg`, `.jpeg`, `.webp`) through `pypdfium2` + `PIL` to `subq-savant-1.4` Vision. Digital parses with missing identifiers or mismatched line math escalate via `_needs_vision_recovery` and `_pick_cleaner_extraction`. Prompt-level vendor grounding combined with normalized `Vendor.name` fallback lookup in `policy.py` keeps matching intact when third-party vouchers drop internal codes like `VND-ACME`.

### Auditability and serverless persistence

Uploaded files and flow transitions get SHA-256 digests (`compute_file_sha256`, `AuditLog`). Database traffic separates pooled runtime queries (`DATABASE_URL` with `pool_pre_ping=True` for Neon scale-to-zero resilience) from direct unpooled connections (`DATABASE_URL_UNPOOLED`) used by Alembic migrations.

---

## Repository layout

```text
crewai-p2p-compliance/
├── vercel.json                        # Vercel Services config (Next.js frontend + FastAPI backend)
├── .env.example                       # Non-secret environment template
├── backend/
│   ├── vercel_app.py                  # Serverless FastAPI entrypoint + /tmp runtime isolation
│   ├── alembic/                       # Database migrations for business + CrewAI HITL tables
│   ├── data/
│   │   ├── contracts/                 # Generated MSA reference PDFs
│   │   └── sample_invoices/           # 10 synthetic P2P edge-case invoices (inv_01 .. inv_10)
│   ├── scripts/
│   │   ├── generate_sample_pdfs.py    # ReportLab + pypdfium2/PIL scanned receipt & invoice generator
│   │   └── seed_neon.py               # Idempotent vendor, contract, PO, and goods receipt seeder
│   ├── src/p2p_flow/
│   │   ├── api/                       # FastAPI routers & Pydantic API contracts
│   │   ├── crews/                     # CrewAI YAML specs + ComplianceCrew sequential builder
│   │   ├── db/                        # SQLAlchemy 2.0 models, Neon engine, repositories
│   │   ├── flow/                      # P2PComplianceFlow, Decimal policy engine, HITL provider
│   │   ├── llm/                       # SubQ Savant factory, schema sanitizer, injection detector
│   │   ├── persistence/               # NeonFlowPersistence (flow_states + pending_feedback)
│   │   └── tools/                     # pdfplumber + pypdfium2 multimodal parser & CrewAI tools
│   └── tests/                         # 26 unit, persistence, API, and live E2E evaluation tests
└── frontend/                          # Next.js 15 App Router UI (/, /approvals, /vendors)
```

---

## Evaluation and verification

The automated suite covers unit math, policy gating, Neon HITL checkpoint roundtrips, FastAPI validation, and 10 end-to-end compliance edge cases (`inv_01` clean auto-approval, `inv_02` quantity overbilling, `inv_03` prohibited fuel surcharge, `inv_04` missed YTD tier rebate, `inv_05` partial warehouse receipt, `inv_06` duplicate replay, `inv_07` expired MSA, `inv_08` `SEC-01` prompt injection, `inv_09` zero-text raster scan via Vision, and `inv_10` prose synonym resolution). Live SubQ Savant text and Vision tests plus browser E2E checks against Neon Postgres (`26 passed` in `pytest`, `next build` exit `0`) verified token accounting, deterministic leakage totals, and async controller HITL resume.

---

## Local setup

### 1. Configure environment

Copy `.env.example` to `.env` and set your own credentials (`.env` and `.neon` are gitignored):

```env
DATABASE_URL=postgresql+psycopg://USER:PASSWORD@ep-xxx-pooler.REGION.aws.neon.tech/neondb?sslmode=require
DATABASE_URL_UNPOOLED=postgresql+psycopg://USER:PASSWORD@ep-xxx.REGION.aws.neon.tech/neondb?sslmode=require
SUBQ_API_KEY=your_live_subq_api_key
```

If `SUBQ_API_KEY` is left as a placeholder, the backend runs its deterministic table extraction, 3-way matching, Neon persistence, and fallback audit pipeline locally (`llm_mode: "offline_fallback"`). Supplying a live key activates `subq-savant-1.4` text/Vision extraction and `ComplianceCrew`.

### 2. Migrate, generate scenarios, and seed Neon

```powershell
cd backend
uv sync
uv run alembic upgrade head
uv run python scripts/generate_sample_pdfs.py
uv run python scripts/seed_neon.py
```

### 3. Run locally or test

```powershell
# Terminal 1: FastAPI backend (http://127.0.0.1:8000)
cd backend
uv run uvicorn p2p_flow.api.main:app --host 127.0.0.1 --port 8000 --reload

# Terminal 2: Next.js Workbench (http://localhost:3000)
cd frontend
npm install
npm run dev

# Full test suite (backend/)
uv run pytest -v
```
