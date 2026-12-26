from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from p2p_flow.api.main import app
from p2p_flow.config import Settings, get_settings

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "data" / "sample_invoices"


def test_health_samples_and_vendors_endpoints(offline_settings: Settings) -> None:
    app.dependency_overrides[get_settings] = lambda: offline_settings
    try:
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            body = health.json()
            assert body["status"] == "ok"
            assert body["database"] == "connected"

            samples = client.get("/api/samples")
            assert samples.status_code == 200
            assert len(samples.json()) == 10

            vendors = client.get("/api/vendors")
            assert vendors.status_code == 200
            codes = {v["vendor_code"] for v in vendors.json()}
            assert {"VND-ACME", "VND-LOGIX"}.issubset(codes)
    finally:
        app.dependency_overrides.clear()


def test_upload_rejects_non_pdf_or_spoofed_image(offline_settings: Settings) -> None:
    app.dependency_overrides[get_settings] = lambda: offline_settings
    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/invoices/upload",
                files={"file": ("bad.txt", b"not a pdf", "text/plain")},
            )
            assert resp.status_code == 400

            spoof = client.post(
                "/api/invoices/upload",
                files={"file": ("fake.png", b"NOTAPNGDATA", "image/png")},
            )
            assert spoof.status_code == 400
    finally:
        app.dependency_overrides.clear()


def test_upload_pause_and_controller_resume_via_api(
    offline_settings: Settings, neon_cleanup
) -> None:
    app.dependency_overrides[get_settings] = lambda: offline_settings
    try:
        with TestClient(app) as client:
            pdf_bytes = (SAMPLE_DIR / "inv_02_overbilled_qty.pdf").read_bytes()
            up_resp = client.post(
                "/api/invoices/upload",
                files={"file": ("inv_02_overbilled_qty.pdf", pdf_bytes, "application/pdf")},
            )
            assert up_resp.status_code == 200
            detail = up_resp.json()
            flow_id = detail["flow_id"]
            invoice_id = detail["id"]
            neon_cleanup(
                flow_id=flow_id,
                invoice_id=invoice_id,
                file_path=Path(detail["pdf_path"]),
            )

            assert detail["status"] == "awaiting_controller"
            assert detail["leakage_cents"] == 100_000

            pending_resp = client.get("/api/approvals/pending")
            assert pending_resp.status_code == 200
            pending_flows = {item["flow_id"] for item in pending_resp.json()}
            assert flow_id in pending_flows

            pdf_resp = client.get(f"/api/invoices/{invoice_id}/pdf")
            assert pdf_resp.status_code == 200
            assert pdf_resp.headers["content-type"].startswith("application/pdf")

            decide_resp = client.post(
                f"/api/approvals/{flow_id}/decide",
                json={
                    "decision": "disputed",
                    "reviewer_note": "Confirmed 8 extra blades unapproved; issuing vendor debit memo.",
                },
            )
            assert decide_resp.status_code == 200
            resumed = decide_resp.json()
            assert resumed["status"] == "disputed"
            assert "debit memo" in (resumed["reviewer_note"] or "")

            pending_after = client.get("/api/approvals/pending").json()
            assert all(item["flow_id"] != flow_id for item in pending_after)
    finally:
        app.dependency_overrides.clear()


def test_corrupted_pdf_returns_400_and_inline_correction_updates_hitl(
    offline_settings: Settings, neon_cleanup
) -> None:
    app.dependency_overrides[get_settings] = lambda: offline_settings
    try:
        with TestClient(app) as client:
            bad = client.post(
                "/api/invoices/upload",
                files={"file": ("broken.pdf", b"%PDF-1.4\ncorrupted body", "application/pdf")},
            )
            assert bad.status_code == 400

            pdf_bytes = (SAMPLE_DIR / "inv_02_overbilled_qty.pdf").read_bytes()
            up_resp = client.post(
                "/api/invoices/upload",
                files={"file": ("inv_02_overbilled_qty.pdf", pdf_bytes, "application/pdf")},
            )
            assert up_resp.status_code == 200
            detail = up_resp.json()
            flow_id = detail["flow_id"]
            invoice_id = detail["id"]
            neon_cleanup(
                flow_id=flow_id,
                invoice_id=invoice_id,
                file_path=Path(detail["pdf_path"]),
            )

            patch_resp = client.patch(
                f"/api/invoices/{invoice_id}/correct",
                json={
                    "invoice_number": "INV-2026-0102-REV1",
                    "notes": "Controller verified invoice number from scan",
                    "confirm_legibility": True,
                },
            )
            assert patch_resp.status_code == 200
            corrected = patch_resp.json()
            assert corrected["invoice_number"] == "INV-2026-0102-REV1"
            assert any(
                log["action"] == "extraction_corrected" for log in corrected["audit_logs"]
            )

            pending_rows = client.get("/api/approvals/pending").json()
            match_row = next(r for r in pending_rows if r["flow_id"] == flow_id)
            assert match_row["invoice_number"] == "INV-2026-0102-REV1"

            decide_resp = client.post(
                f"/api/approvals/{flow_id}/decide",
                json={"decision": "disputed", "reviewer_note": "Disputed after correction"},
            )
            assert decide_resp.status_code == 200
            assert decide_resp.json()["invoice_number"] == "INV-2026-0102-REV1"
            assert decide_resp.json()["status"] == "disputed"
    finally:
        app.dependency_overrides.clear()
