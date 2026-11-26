"""PDF -> lines of text, page by page.

pdfplumber gives us words with coordinates, so we rebuild lines ourselves and can spot
two-column pages. Pages with no text layer are OCR'd with Tesseract; if pdfplumber
cannot open a damaged file we fall back to pdfium's text.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field
from statistics import median

log = logging.getLogger(__name__)


@dataclass
class PdfPages:
    pages: list[list[str]]
    page_count: int
    ocr_pages: list[int] = field(default_factory=list)
    multi_column_pages: int = 0
    method: str = "pdfplumber"


def extract_pdf(
    data: bytes,
    ocr_enabled: bool = True,
    ocr_lang: str = "eng",
    ocr_dpi: int = 300,
    min_chars: int = 120,
    tesseract_cmd: str | None = None,
) -> PdfPages:
    pages: list[list[str]] = []
    ocr_pages: list[int] = []
    multi = 0
    method = "pdfplumber"
    try:
        import pdfplumber

        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for index, page in enumerate(pdf.pages):
                try:
                    lines, columns = page_lines(page)
                except Exception as exc:  # one bad page must not kill the document
                    log.debug("pdfplumber failed on page %d: %s", index + 1, exc)
                    lines, columns = _pdfium_page_lines(data, index), 1
                if columns > 1:
                    multi += 1
                pages.append(lines)
    except Exception as exc:
        log.info("pdfplumber could not open the PDF (%s); using pdfium text", exc)
        method = "pdfium"
        pages = _pdfium_all_pages(data)

    if ocr_enabled:
        for index, lines in enumerate(pages):
            if sum(len(x) for x in lines) >= min_chars:
                continue
            ocr = _ocr_page(data, index, ocr_lang, ocr_dpi, tesseract_cmd)
            if ocr and sum(len(x) for x in ocr) > sum(len(x) for x in lines):
                pages[index] = ocr
                ocr_pages.append(index + 1)
    return PdfPages(pages=pages, page_count=len(pages), ocr_pages=ocr_pages,
                    multi_column_pages=multi, method=method)


# --- layout ---
def page_lines(page) -> tuple[list[str], int]:
    words = page.extract_words(use_text_flow=False, keep_blank_chars=False, x_tolerance=1.5, y_tolerance=3)
    if not words:
        return [], 1
    gutter = find_gutter(words, float(page.width), float(page.height))
    if gutter is not None:
        left = [w for w in words if (w["x0"] + w["x1"]) / 2 < gutter]
        right = [w for w in words if (w["x0"] + w["x1"]) / 2 >= gutter]
        return words_to_lines(left) + words_to_lines(right), 2
    return words_to_lines(words), 1


def find_gutter(words: list[dict], width: float, height: float, bin_size: float = 2.0) -> float | None:
    """Return the x of a central empty column separating two text columns, or None."""
    body = [w for w in words if 0.08 * height < w["top"] < 0.92 * height]
    if len(body) < 40:
        return None
    nbins = int(width / bin_size) + 1
    coverage = [0] * nbins
    for w in body:
        for b in range(max(0, int(w["x0"] / bin_size)), min(nbins, int(w["x1"] / bin_size) + 1)):
            coverage[b] += 1
    lo, hi = int(0.3 * width / bin_size), int(0.7 * width / bin_size)
    best: tuple[int, int] | None = None
    run_start = None
    for b in range(lo, hi + 1):
        if coverage[b] == 0:
            if run_start is None:
                run_start = b
        else:
            if run_start is not None and (best is None or b - run_start > best[1] - best[0]):
                best = (run_start, b)
            run_start = None
    if run_start is not None and (best is None or hi + 1 - run_start > best[1] - best[0]):
        best = (run_start, hi + 1)
    if best is None or (best[1] - best[0]) * bin_size < 8:
        return None
    gx0, gx1 = best[0] * bin_size, best[1] * bin_size
    left = [w for w in body if w["x1"] <= gx0 + bin_size]
    right = [w for w in body if w["x0"] >= gx1 - bin_size]
    if len(left) < 0.25 * len(body) or len(right) < 0.25 * len(body):
        return None
    # real columns share rows: both sides must have text on many of the same lines
    rows_left = {round(w["top"] / 4) for w in left}
    rows_right = {round(w["top"] / 4) for w in right}
    shared = len(rows_left & rows_right)
    if shared < 0.3 * min(len(rows_left), len(rows_right)):
        return None
    return (gx0 + gx1) / 2


def words_to_lines(words: list[dict]) -> list[str]:
    if not words:
        return []
    words = sorted(words, key=lambda w: (round(w["top"], 1), w["x0"]))
    heights = [w["bottom"] - w["top"] for w in words if w["bottom"] > w["top"]]
    tol = max(2.0, 0.5 * (median(heights) if heights else 10.0))
    lines: list[list[dict]] = []
    current: list[dict] = []
    current_top: float | None = None
    for w in words:
        if current_top is None or abs(w["top"] - current_top) <= tol:
            current.append(w)
            current_top = w["top"] if current_top is None else current_top
        else:
            lines.append(current)
            current = [w]
            current_top = w["top"]
    if current:
        lines.append(current)
    out = []
    for line in lines:
        line.sort(key=lambda w: w["x0"])
        out.append(" ".join(w["text"] for w in line).strip())
    return [x for x in out if x]


# --- pdfium ---
def _pdfium_all_pages(data: bytes) -> list[list[str]]:
    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(data)
        out = []
        for i in range(len(pdf)):
            textpage = pdf[i].get_textpage()
            out.append([x.strip() for x in textpage.get_text_range().splitlines() if x.strip()])
        return out
    except Exception as exc:
        log.warning("pdfium could not read the PDF either: %s", exc)
        return []


def _pdfium_page_lines(data: bytes, index: int) -> list[str]:
    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(data)
        text = pdf[index].get_textpage().get_text_range()
        return [x.strip() for x in text.splitlines() if x.strip()]
    except Exception:
        return []


# --- OCR ---
def ocr_available(tesseract_cmd: str | None = None) -> bool:
    try:
        import pytesseract

        if tesseract_cmd:
            pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def _ocr_page(data: bytes, index: int, lang: str, dpi: int, tesseract_cmd: str | None) -> list[str]:
    try:
        import pypdfium2 as pdfium
        import pytesseract

        if tesseract_cmd:
            pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
        pdf = pdfium.PdfDocument(data)
        image = pdf[index].render(scale=dpi / 72).to_pil()
        text = pytesseract.image_to_string(image, lang=lang, config="--psm 3")
        return [x.strip() for x in text.splitlines() if x.strip()]
    except Exception as exc:
        log.debug("OCR unavailable for page %d: %s", index + 1, exc)
        return []
