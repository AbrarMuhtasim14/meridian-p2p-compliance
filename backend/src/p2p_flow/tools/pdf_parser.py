from __future__ import annotations

import base64
import hashlib
import io
import re
from dataclasses import dataclass
from pathlib import Path

import pdfplumber
import pypdfium2 as pdfium
from PIL import Image, ImageOps

SUPPORTED_IMAGE_SUFFIXES: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp"})
SUPPORTED_UPLOAD_SUFFIXES: frozenset[str] = frozenset({".pdf", *SUPPORTED_IMAGE_SUFFIXES})


@dataclass(frozen=True)
class ParsedPdfDocument:
    """Extracted text, structured tables, Vision routing metadata, and SHA-256 digest."""

    file_path: str
    sha256: str
    page_count: int
    raw_text: str
    tables_text: str
    source_kind: str = "pdf"
    needs_vision: bool = False
    vision_reason: str = ""


def compute_file_sha256(file_path: str | Path) -> str:
    """Compute SHA-256 hex digest of a file on disk."""
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def detect_upload_media_type(filename: str, payload: bytes) -> str | None:
    """Validate upload extension against real magic bytes and return MIME type or None."""
    suffix = Path(filename or "").suffix.lower()
    if suffix == ".pdf":
        return "application/pdf" if len(payload) >= 8 and payload.startswith(b"%PDF") else None
    if suffix == ".png":
        return "image/png" if payload.startswith(b"\x89PNG\r\n\x1a\n") else None
    if suffix in (".jpg", ".jpeg"):
        return "image/jpeg" if payload.startswith(b"\xff\xd8\xff") else None
    if suffix == ".webp":
        return (
            "image/webp"
            if len(payload) >= 12 and payload[:4] == b"RIFF" and payload[8:12] == b"WEBP"
            else None
        )
    return None


def _encode_pil_image_data_uri(img: Image.Image, *, max_dim_px: int = 1600) -> str:
    rgb = ImageOps.exif_transpose(img).convert("RGB")
    if max(rgb.size) > max_dim_px:
        rgb.thumbnail((max_dim_px, max_dim_px), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def render_document_to_image_data_uris(
    file_path: str | Path,
    *,
    max_pages: int = 4,
    max_dim_px: int = 1600,
    scale: float = 2.0,
) -> list[str]:
    """Render an invoice PDF (via pypdfium2) or image receipt into base64 PNG data URIs."""
    path = Path(file_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Document file not found: {path}")

    suffix = path.suffix.lower()
    if suffix in SUPPORTED_IMAGE_SUFFIXES:
        with Image.open(path) as img:
            return [_encode_pil_image_data_uri(img, max_dim_px=max_dim_px)]

    if suffix != ".pdf":
        raise ValueError(f"Unsupported document extension for Vision rendering: {suffix}")

    uris: list[str] = []
    pdf = pdfium.PdfDocument(str(path))
    try:
        total_pages = min(len(pdf), max_pages)
        for idx in range(total_pages):
            page = pdf[idx]
            try:
                bitmap = page.render(scale=scale)
                pil_img = bitmap.to_pil()
                try:
                    uris.append(_encode_pil_image_data_uri(pil_img, max_dim_px=max_dim_px))
                finally:
                    pil_img.close()
            finally:
                page.close()
    finally:
        pdf.close()

    return uris


def parse_invoice_document(file_path: str | Path) -> ParsedPdfDocument:
    """Parse a digital PDF, scanned-image PDF, or image receipt deterministically."""
    path = Path(file_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Document file not found: {path}")

    sha256 = compute_file_sha256(path)
    suffix = path.suffix.lower()

    if suffix in SUPPORTED_IMAGE_SUFFIXES:
        with Image.open(path) as img:
            img.verify()
        return ParsedPdfDocument(
            file_path=str(path),
            sha256=sha256,
            page_count=1,
            raw_text="",
            tables_text="",
            source_kind="image",
            needs_vision=True,
            vision_reason="image_receipt_upload",
        )

    page_texts: list[str] = []
    table_blocks: list[str] = []

    with pdfplumber.open(path) as pdf:
        page_count = len(pdf.pages)
        for idx, page in enumerate(pdf.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                page_texts.append(f"--- PAGE {idx} ---\n{text}")

            tables = page.extract_tables() or []
            for t_idx, table in enumerate(tables, start=1):
                rows = [
                    " | ".join((cell or "").replace("\n", " ").strip() for cell in row)
                    for row in table
                    if any((cell or "").strip() for cell in row)
                ]
                if rows:
                    table_blocks.append(f"[Page {idx} Table {t_idx}]\n" + "\n".join(rows))

    raw_text = "\n\n".join(page_texts)
    tables_text = "\n\n".join(table_blocks)
    compact_text_len = len(re.sub(r"\s+", "", raw_text))

    needs_vision = compact_text_len < 60
    vision_reason = "scanned_or_sparse_pdf_text" if needs_vision else ""

    return ParsedPdfDocument(
        file_path=str(path),
        sha256=sha256,
        page_count=page_count,
        raw_text=raw_text,
        tables_text=tables_text,
        source_kind="pdf",
        needs_vision=needs_vision,
        vision_reason=vision_reason,
    )


def parse_pdf_document(file_path: str | Path) -> ParsedPdfDocument:
    """Backwards-compatible alias for parse_invoice_document."""
    return parse_invoice_document(file_path)
