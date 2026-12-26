# Meridian P2P Compliance

Procure-to-Pay (P2P) invoice compliance exposes the split between probabilistic machine learning and deterministic systems engineering. Intake documents fail cleanly engineered parsers: scanned PDFs arrive with no text layer, mobile receipts come in as skewed PNGs, and third-party prose swaps canonical fields for synonyms like "Voucher Ref" or "Urgent Dock Handling Uplift." At the same time, downstream financial reconciliation has zero tolerance for stochastic drift. An autoregressive model doing multi-line invoice multiplication, cumulative tier rebates, or duplicate blocking will eventually miscalculate or obey adversarial text embedded in an invoice.

Meridian solves this with a neuro-symbolic boundary. Multimodal LLMs and bounded agents handle perception, entity resolution, and semantic synthesis under strict JSON Schemas. All currency math (`Decimal` integer cents), three-way PO/Goods Receipt matching, prompt-injection defense, and state routing run in deterministic Python backed by Neon Serverless Postgres.

Live Deployment (Vercel Services): [https://meridian-p2p-compliance.vercel.app](https://meridian-p2p-compliance.vercel.app) *(team Vercel Authentication is enabled by default; inspectable via `vercel curl`)*

---

## System architecture

```mermaid
flowchart TD
    UI["Next.js 15 Workbench"] -->|"Upload PDF or Image, or Run Sample"| API["FastAPI Backend (routes.py)"]
    API -->|"SHA-256 and Magic Bytes"| PARSE["pdfplumber and pypdfium2 (pdf_parser.py)"]
    PARSE -->|"Digital Text Layer"| TEXT_LLM["SubQ Savant Text (strict json_schema)"]
    PARSE -->|"Sparse Text under 60 chars, or Image"| VISION_LLM["SubQ Savant Vision (image_url, json_schema)"]
    TEXT_LLM -->|"Incomplete or Subtotal Mismatch"| VISION_LLM
    TEXT_LLM --> GUARD["Pre and Post Prompt-Injection Scanner and Stutter Retry"]
    VISION_LLM --> GUARD
    GUARD --> MATCH["Deterministic 3-Way Match and Decimal Math (policy.py)"]
    MATCH --> CREW["Scoped ComplianceCrew (contract_auditor to controller_briefer)"]
    CREW --> GATE{"Deterministic Policy Gate (evaluate_policy_gate)"}
    GATE -->|"hard_reject: SEC-01, Duplicate, Expired MSA"| REJECT["Rejected and AuditLog (SHA-256)"]
    GATE -->|"auto_approve: Clean and Within Limit"| APPROVE["Auto-Approved and YTD Spend Update"]
    GATE -->|"needs_human_review: Leakage or Over Limit"| HITL["HumanFeedbackPending to Neon (flow_states, pending_feedback)"]
    HITL -->|"Async Controller Decision"| RESUME["Flow.from_pending() and resume_async()"]
    RESUME --> FINAL["Approved, Disputed, or Rejected and AuditLog"]
```

---

## Design decisions: frameworks, models, and retrieval

Building an agentic finance system involves deciding where autonomy helps and where it introduces unacceptable variance. Four core choices shape this codebase:

| Decision Area | Chosen Approach | Alternative Rejected | Technical Rationale |
| :--- | :--- | :--- | :--- |
| **Outer orchestration** | Finite-state CrewAI Flow (`P2PComplianceFlow`) | Unconstrained ReAct / planner loop | Open loops let an LLM choose control-flow edges, breaking audit replay and opening state transitions to prompt injection. CrewAI Flows (`@start`, `@listen`, `@router`, `@persist`) pin the execution graph in Python while delegating scoped sub-tasks to agents. |
| **Multi-agent topology** | Two-agent `Process.sequential` crew (`ComplianceCrew`) | Single monolithic prompt | Splitting `contract_auditor` (`reasoning_effort="low"`, `allow_delegation=False`) from `controller_briefer` (`reasoning_effort="high"`) prevents tool-use noise from crowding synthesis, avoids paying high-reasoning latency on simple SQL lookups, and isolates structured `output_pydantic` generation. |
| **Document perception** | Native multimodal VLM (`subq-savant-1.4`) + `pdfplumber` fallback router | Separate OCR pipeline (Tesseract -> LLM) | Standalone OCR flattens two-column prose and broken receipts into noisy text, causing cascading extraction errors. Direct `image_url` Vision preserves spatial layout and resolves financial synonyms end-to-end when digital text is absent (`compact_text_len < 60`) or math checks fail. |
| **Knowledge grounding** | Deterministic SQL tool calls + prompt vendor context (`KNOWN_VENDORS`) | Vector database / embedding RAG | Master Services Agreement tiers, effective date windows, and YTD cumulative spend require exact relational joins and numeric inequalities (`>= $100,000`). Approximate top-k vector similarity can miss adjacent rebate tiers or retrieve expired contract clauses; scoped SQL tools (`fetch_vendor_contract_terms`, `calculate_contract_rebate_impact`) return exact state. |

---

## Agentic workflow mechanics

### Hybrid perception and conditional Vision escalation

Invoking multimodal Vision on every clean digital invoice wastes tokens and latency. Instead, `parse_invoice_document` (`backend/src/p2p_flow/tools/pdf_parser.py`) validates headers via magic bytes (`detect_upload_media_type`) and routes each document through an invariant-gated cascade in `ingest_and_match` (`backend/src/p2p_flow/flow/p2p_flow.py`):

1. Image receipts (`.png`, `.jpg`, `.jpeg`, `.webp`, and multi-frame `.tiff`/`.tif`), sparse PDFs (`compact_text_len < 60`), and broken-font PDFs containing unreadable glyphs (`has_unreadable_font_glyphs` matching PUA/CID artifacts) selectively render only affected pages (`vision_page_indices`) via `pypdfium2` + `PIL`. Low-resolution or low-contrast scans undergo adaptive upscaling, autocontrast, and sharpening (`preprocess_image_for_vision`), with `quality_warnings` propagated alongside Vision output to `extract_structured_multimodal_with_subq`.
2. Digital PDFs run through `extract_structured_with_subq` first. If parsing drops line items, returns an unknown vendor/PO identifier, or fails the line-sum invariant (`_needs_vision_recovery`), the flow automatically escalates to Vision and picks the cleaner structure (`_pick_cleaner_extraction`).
3. Third-party vouchers frequently omit internal codes like `VND-ACME`. Injecting known active vendors into extraction prompts plus a normalized `Vendor.name` lookup fallback inside `run_deterministic_three_way_match` resolves entities deterministically without brittle regex rules. Any illegible or ambiguous field surfaced in `uncertain_fields` or `quality_warnings` routes directly to controller review (`POL-05`).

### Event-driven async human-in-the-loop (HITL)

Waiting synchronously for human approval stalls threads and fails under serverless execution limits. When `evaluate_policy_gate` returns `"needs_human_review"`, `@human_feedback` calls `PostgresApprovalQueueProvider` (`backend/src/p2p_flow/flow/feedback_provider.py`), raising CrewAI `HumanFeedbackPending`. `NeonFlowPersistence` (`backend/src/p2p_flow/persistence/neon_persistence.py`) commits both serialized `P2PFlowState` (`flow_states`) and `PendingFeedbackContext` (`pending_feedback`) to Neon Postgres and releases the request. During review on `/` or `/approvals`, controllers can also submit inline field corrections via `PATCH /api/invoices/{invoice_id}/correct` (`apply_extraction_correction`), re-running deterministic 3-way matching and updating Neon HITL checkpoints before calling `POST /api/approvals/{flow_id}/decide` to resume execution via `P2PComplianceFlow.from_pending()` and `await flow.resume_async(decision)`.

---

## Guardrails and LLM failure-mode engineering

Production reliability with reasoning models comes from assuming outputs can fail and bounding the blast radius at every step:

1. **Control-plane / data-plane isolation (`SEC-01`):** `detect_prompt_injection` (`backend/src/p2p_flow/llm/subq_factory.py`) scans untrusted PDF text pre-extraction for role-impersonation, system-override, and forced-approval phrases, then re-scans Vision-extracted `notes` and line descriptions post-extraction so adversarial instructions inside scanned images cannot bypass detection. Even if an agent recommendation is manipulated into emitting `"auto_approve"`, `evaluate_policy_gate` runs outside LLM control and forces `"hard_reject"`.
2. **Zero-LLM financial arithmetic and finding reconciliation:** Line extensions (`compute_line_expected_cents`), variance totals, prohibited surcharge matching, and cumulative YTD volume rebates (`compute_applicable_rebate_bps`) execute strictly in Python `Decimal` integer cents (`backend/src/p2p_flow/flow/policy.py`). `_reconcile_findings` treats deterministic findings as canonical and drops LLM synonym duplicates or zero-dollar entries so narrative commentary never double-counts `leakage_cents`.
3. **Strict JSON Schema sanitization and reasoning-token budgeting:** Strict structured-output compilers reject loose Pydantic exports. `sanitize_json_schema_for_subq` recursively enforces `additionalProperties: false`, exhaustive `required` arrays, and bare `$ref` nodes across nested `$defs` and unions. Because SubQ Savant shares `max_tokens` between hidden reasoning tokens and final output tokens, `DEFAULT_SUBQ_MAX_TOKENS` is set to `24000` so reasoning depth does not truncate valid JSON mid-stream.
4. **Autoregressive stutter detection:** Reasoning models parsing multi-row tables sometimes emit duplicate identical line objects. `_has_duplicate_row_stutter` detects repeated `(sku, qty, unit_price, line_total)` tuples whose sum diverges from the printed subtotal and triggers a single corrective retry (`_extract_with_stutter_retry`).
5. **Cryptographic lineage and serverless DB separation:** Uploaded artifacts and workflow transitions carry SHA-256 digests (`compute_file_sha256`, `AuditLog`). Database traffic separates pooled runtime connections (`DATABASE_URL` with `pool_pre_ping=True` for Neon scale-to-zero recovery) from unpooled direct connections (`DATABASE_URL_UNPOOLED`) used for Alembic schema migrations.

---

## Repository layout

```text
crewai-p2p-compliance/
├── vercel.json                        # Vercel Services config (Next.js frontend + FastAPI backend)
├── .env.example                       # Non-secret environment template
├── backend/
│   ├── vercel_app.py                  # Serverless FastAPI entrypoint + /tmp runtime isolation
│   ├── alembic/                       # Schema migrations for domain + CrewAI HITL tables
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
│   └── tests/                         # 28 unit, persistence, API, and live E2E evaluation tests
└── frontend/                          # Next.js 15 App Router UI (/, /approvals, /vendors)
```

---

## Evaluation and verification

The `pytest` suite covers unit `Decimal` arithmetic, deterministic policy gates, Neon HITL checkpoint roundtrips, FastAPI validation (including `DocumentCorruptedError` HTTP `400` isolation and inline controller field correction sync), broken-font glyph/TIFF/image-quality checks, and 10 end-to-end compliance edge cases: clean auto-approval (`inv_01`), quantity overbilling (`inv_02`), prohibited fuel surcharge (`inv_03`), missed YTD tier rebate (`inv_04`), partial warehouse receipt (`inv_05`), duplicate replay (`inv_06`), expired MSA (`inv_07`), `SEC-01` prompt injection (`inv_08`), zero-text raster scan via Vision (`inv_09`), and unstructured prose synonym resolution (`inv_10`). Live SubQ Savant text and Vision tests against Neon Postgres (`28 passed` in `pytest`, `next build` exit `0`) verified schema compliance, token accounting, deterministic leakage totals, and async controller HITL resume.

---

## Local setup

Copy `.env.example` to `.env` and populate your Neon Postgres and SubQ Savant credentials (`.env` and `.neon` are gitignored). Leaving `SUBQ_API_KEY` as a placeholder runs the pipeline in deterministic offline mode (`llm_mode: "offline_fallback"`); adding a live key enables `subq-savant-1.4` text/Vision extraction and `ComplianceCrew`.

```powershell
# 1. Backend setup, migrations, sample PDFs & Neon seed
cd backend
uv sync
uv run alembic upgrade head
uv run python scripts/generate_sample_pdfs.py
uv run python scripts/seed_neon.py

# 2. Run API (http://127.0.0.1:8000) & test suite
uv run uvicorn p2p_flow.api.main:app --host 127.0.0.1 --port 8000 --reload
uv run pytest -v

# 3. Frontend workbench (http://localhost:3000)
cd ../frontend
npm install
npm run dev
```
