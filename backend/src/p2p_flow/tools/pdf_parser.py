from __future__ import annotations

import base64
import hashlib
import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import pdfplumber
import pypdfium2 as pdfium
from PIL import Image, ImageEnhance, ImageFilter, ImageOps, ImageSequence, ImageStat

SUPPORTED_IMAGE_SUFFIXES: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".tiff", ".tif"}
)
SUPPORTED_UPLOAD_SUFFIXES: frozenset[str] = frozenset({".pdf", *SUPPORTED_IMAGE_SUFFIXES})

_UNREADABLE_GLYPH_RE = re.compile(r"[\uE000-\uF8FF\uFFFD]|[\U000F0000-\U0010FFFF]|\(cid:\d+\)")


class DocumentCorruptedError(ValueError):
    """Raised when an invoice PDF or image fails structural decoding."""


def has_unreadable_font_glyphs(text: str) -> bool:
    """Detect Private Use Area, replacement chars, or CID artifacts from broken PDF font maps."""
    return bool(text and _UNREADABLE_GLYPH_RE.search(text))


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
    vision_page_indices: tuple[int, ...] = ()
    quality_warnings: tuple[str, ...] = ()


def compute_file_sha256(file_path: str | Path) -> str:
    """Compute SHA-256 hex digest of a file on disk."""
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def detect_upload_media_type(filename: str, payload: bytes) -> str | None:
    """Validate upload extension against real magic bytes and return MIME type or None."""
    if not payload:
        return None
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
    if suffix in (".tiff", ".tif"):
        return (
            "image/tiff"
            if len(payload) >= 4 and payload[:4] in (b"II*\x00", b"MM\x00*")
            else None
        )
    return None


def assess_image_quality(img: Image.Image) -> tuple[float, list[str]]:
    """Return a [0..1] legibility score and warning flags for scanned/captured invoice images."""
    warnings: list[str] = []
    gray = img.convert("L")
    width, height = gray.size
    stat = ImageStat.Stat(gray)
    stddev = float(stat.stddev[0]) if stat.stddev else 0.0
    mean = float(stat.mean[0]) if stat.mean else 128.0
    lo, hi = gray.getextrema()
    dynamic_range = int(hi) - int(lo)

    score = 1.0
    if min(width, height) < 400:
        warnings.append("low_resolution_image")
        score -= 0.30
    if dynamic_range < 90 or stddev < 6.0:
        warnings.append("low_contrast_image")
        score -= 0.30
    if mean < 45.0 or mean > 248.0:
        warnings.append("extreme_brightness_exposure")
        score -= 0.20

    return max(0.0, round(score, 3)), warnings


def preprocess_image_for_vision(
    img: Image.Image,
    *,
    max_dim_px: int = 1600,
    min_dim_px: int = 900,
    enhance_low_quality: bool = True,
) -> tuple[Image.Image, list[str]]:
    """Normalize EXIF orientation, upscale small scans, and enhance low-contrast images."""
    rgb = ImageOps.exif_transpose(img).convert("RGB")
    _, warnings = assess_image_quality(rgb)

    if enhance_low_quality and warnings:
        if max(rgb.size) < min_dim_px:
            scale = min_dim_px / max(1, max(rgb.size))
            new_size = (max(1, int(rgb.width * scale)), max(1, int(rgb.height * scale)))
            rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
        if "low_contrast_image" in warnings or "extreme_brightness_exposure" in warnings:
            rgb = ImageOps.autocontrast(rgb, cutoff=1)
            rgb = ImageEnhance.Contrast(rgb).enhance(1.35)
        rgb = rgb.filter(ImageFilter.SHARPEN)

    if max(rgb.size) > max_dim_px:
        rgb.thumbnail((max_dim_px, max_dim_px), Image.Resampling.LANCZOS)

    return rgb, warnings


def _encode_pil_image_data_uri(
    img: Image.Image,
    *,
    max_dim_px: int = 1600,
    enhance_low_quality: bool = True,
) -> tuple[str, list[str]]:
    processed, warnings = preprocess_image_for_vision(
        img,
        max_dim_px=max_dim_px,
        enhance_low_quality=enhance_low_quality,
    )
    buf = io.BytesIO()
    processed.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}", warnings


def render_document_pages_with_quality(
    file_path: str | Path,
    *,
    page_indices: Sequence[int] | None = None,
    max_pages: int = 4,
    max_dim_px: int = 1600,
    scale: float = 2.0,
) -> tuple[list[str], list[str]]:
    """Render selected PDF pages (via pypdfium2) or image frames to PNG data URIs + warnings."""
    path = Path(file_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Document file not found: {path}")

    suffix = path.suffix.lower()
    uris: list[str] = []
    warnings: list[str] = []
    seen_warnings: set[str] = set()

    def _add_warnings(items: list[str]) -> None:
        for w in items:
            if w not in seen_warnings:
                seen_warnings.add(w)
                warnings.append(w)

    if suffix in SUPPORTED_IMAGE_SUFFIXES:
        try:
            with Image.open(path) as img:
                n_frames = int(getattr(img, "n_frames", 1))
                selected = (
                    list(page_indices)[:max_pages]
                    if page_indices is not None
                    else list(range(min(n_frames, max_pages)))
                )
                for idx in selected:
                    if 0 <= idx < n_frames:
                        img.seek(idx)
                        frame_copy = img.copy()
                        try:
                            uri, w = _encode_pil_image_data_uri(frame_copy, max_dim_px=max_dim_px)
                            uris.append(uri)
                            _add_warnings(w)
                        finally:
                            frame_copy.close()
        except Exception as exc:
            raise DocumentCorruptedError(f"Corrupted image file '{path.name}': {exc}") from exc
        return uris, warnings

    if suffix != ".pdf":
        raise ValueError(f"Unsupported document extension for Vision rendering: {suffix}")

    try:
        pdf = pdfium.PdfDocument(str(path))
    except Exception as exc:
        raise DocumentCorruptedError(f"Corrupted PDF file '{path.name}': {exc}") from exc

    try:
        total = len(pdf)
        selected = (
            [idx for idx in page_indices if 0 <= idx < total][:max_pages]
            if page_indices is not None
            else list(range(min(total, max_pages)))
        )
        for idx in selected:
            page = pdf[idx]
            try:
                bitmap = page.render(scale=scale)
                try:
                    pil_img = bitmap.to_pil()
                    try:
                        uri, w = _encode_pil_image_data_uri(pil_img, max_dim_px=max_dim_px)
                        uris.append(uri)
                        _add_warnings(w)
                    finally:
                        pil_img.close()
                finally:
                    bitmap.close()
            finally:
                page.close()
    finally:
        pdf.close()

    return uris, warnings


def render_document_to_image_data_uris(
    file_path: str | Path,
    *,
    page_indices: Sequence[int] | None = None,
    max_pages: int = 4,
    max_dim_px: int = 1600,
    scale: float = 2.0,
) -> list[str]:
    """Render an invoice PDF (via pypdfium2) or image receipt into base64 PNG data URIs."""
    uris, _ = render_document_pages_with_quality(
        file_path,
        page_indices=page_indices,
        max_pages=max_pages,
        max_dim_px=max_dim_px,
        scale=scale,
    )
    return uris


def parse_invoice_document(file_path: str | Path) -> ParsedPdfDocument:
    """Parse a digital PDF, broken-font/scanned PDF, or single/multi-frame image receipt."""
    path = Path(file_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Document file not found: {path}")

    sha256 = compute_file_sha256(path)
    suffix = path.suffix.lower()

    if suffix in SUPPORTED_IMAGE_SUFFIXES:
        quality_warnings: list[str] = []
        seen_warnings: set[str] = set()
        frame_count = 0
        try:
            with Image.open(path) as img:
                for frame in ImageSequence.Iterator(img):
                    frame_count += 1
                    rgb = ImageOps.exif_transpose(frame).convert("RGB")
                    try:
                        _, frame_warnings = assess_image_quality(rgb)
                        for w in frame_warnings:
                            if w not in seen_warnings:
                                seen_warnings.add(w)
                                quality_warnings.append(w)
                    finally:
                        rgb.close()
        except Exception as exc:
            raise DocumentCorruptedError(f"Corrupted image file '{path.name}': {exc}") from exc

        return ParsedPdfDocument(
            file_path=str(path),
            sha256=sha256,
            page_count=max(1, frame_count),
            raw_text="",
            tables_text="",
            source_kind="image",
            needs_vision=True,
            vision_reason="image_receipt_upload",
            vision_page_indices=tuple(range(max(1, frame_count))),
            quality_warnings=tuple(quality_warnings),
        )

    page_texts: list[str] = []
    table_blocks: list[str] = []
    vision_pages: list[int] = []
    found_unreadable_glyphs = False

    try:
        with pdfplumber.open(path) as pdf:
            page_count = len(pdf.pages)
            for idx, page in enumerate(pdf.pages, start=1):
                text = (page.extract_text() or "").strip()
                page_compact_len = len(re.sub(r"\s+", "", text))
                page_bad_glyphs = has_unreadable_font_glyphs(text)
                if page_bad_glyphs:
                    found_unreadable_glyphs = True
                if page_compact_len < 60 or page_bad_glyphs:
                    vision_pages.append(idx - 1)
                if text and not page_bad_glyphs:
                    page_texts.append(f"--- PAGE {idx} ---\n{text}")

                tables = page.extract_tables() or []
                for t_idx, table in enumerate(tables, start=1):
                    rows = [
                        " | ".join((cell or "").replace("\n", " ").strip() for cell in row)
                        for row in table
                        if any((cell or "").strip() for cell in row)
                    ]
                    if rows and not any(has_unreadable_font_glyphs(r) for r in rows):
                        table_blocks.append(f"[Page {idx} Table {t_idx}]\n" + "\n".join(rows))
    except Exception as exc:
        raise DocumentCorruptedError(f"Corrupted PDF file '{path.name}': {exc}") from exc

    raw_text = "\n\n".join(page_texts)
    tables_text = "\n\n".join(table_blocks)
    compact_text_len = len(re.sub(r"\s+", "", raw_text))

    needs_vision = bool(vision_pages) or compact_text_len < 60
    if found_unreadable_glyphs:
        vision_reason = "corrupted_or_unreadable_font_glyphs"
    elif needs_vision:
        vision_reason = "scanned_or_sparse_pdf_text"
    else:
        vision_reason = ""

    return ParsedPdfDocument(
        file_path=str(path),
        sha256=sha256,
        page_count=page_count,
        raw_text=raw_text,
        tables_text=tables_text,
        source_kind="pdf",
        needs_vision=needs_vision,
        vision_reason=vision_reason,
        vision_page_indices=tuple(vision_pages),
        quality_warnings=(),
    )


def parse_pdf_document(file_path: str | Path) -> ParsedPdfDocument:
    """Backwards-compatible alias for parse_invoice_document."""
    return parse_invoice_document(file_path)
