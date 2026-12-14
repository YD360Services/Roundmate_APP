"""Text extraction from uploaded documents (PDF, DOCX, plain text), verified against the file (LLD #34/#52).

Originals are not kept (no object storage), so the text taken at upload is the only copy. It is therefore
checked against the file itself before it is saved, and anything missed is extracted again:

- PDF: each page is extracted on its own. A page that gives little or no text is retried in layout mode. A page
  that still has no text but carries images (a scanned page, a picture resume) has its images read by OCR.
  A page that draws text the parser can't decode (a font with no Unicode map) is reported, not silently dropped.
- DOCX: the extraction walks the body in document order (paragraphs and tables) plus headers and footers, then is
  compared with every text run in the file's XML (`w:t` in document, headers, footers, footnotes, endnotes, text
  boxes). Paragraphs the first pass missed are added back; if coverage is still short, the raw XML text is used.
  Embedded pictures are read by OCR only when the document's own text is thin (a resume pasted in as an image).
- Plain text: BOM-aware decoding (UTF-8, UTF-16), falling back to cp1252, with a count of undecodable bytes.

Images and diagrams (knowledge documents; resumes only get the image-only OCR above):
- Embedded pictures on pages that also have text (architecture diagrams, charts, screenshots) are sent to the
  vision model to be described: every label copied, plus the structure (components, arrows, flow, values). The model
  answers SKIP for photos, logos and decoration. Small images and images repeated on several pages (logos,
  watermarks) are skipped before any call.
- PDF diagrams drawn as vector shapes (exports from PowerPoint, Visio, draw.io) have no picture to send, so a page
  with many curves / diagonal lines is rendered to an image (pypdfium2) and described. Tables (only straight
  horizontal/vertical lines) and template decoration repeated on several pages don't trigger this.
- DOCX charts and SmartArt are read from their XML (titles, series, values, node text): no vision call.
- Descriptions are inserted where the figure is: on its page (PDF) or at its place in the body (DOCX).

Vision calls (OCR and descriptions) go to the configured vision model, so the image goes to that provider like a
screenshot does; they are bounded in count, size and time. Every result carries an ExtractionReport with counts
only (never content), so uploads can say what was read, retried, recovered, described or could not be read.

CPU-bound parts are sync; async callers use `extract_document_verified`, which runs them in a separate
low-priority process (app.services.cpu_pool) so parsing never holds the live API's GIL.
"""
import asyncio
import base64
import hashlib
import io
import logging
import re
import threading
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# pypdf and python-docx (about 39 MB together) are imported inside the functions that parse files, not here,
# so a web process that never parses a document (parsing runs in app.services.cpu_pool) never loads them.

logger = logging.getLogger("roundmate.document_text")

MIN_PAGE_CHARS = 40            # a page with fewer letters/digits than this is retried / checked for images
THIN_DOC_CHARS = 200           # a DOCX with less own text than this gets its pictures OCR'd
DOCX_MIN_COVERAGE = 0.98       # share of the file's words the extraction must contain
MAX_OCR_IMAGES = 10
MAX_OCR_IMAGE_BYTES = 5 * 1024 * 1024
MIN_OCR_IMAGE_BYTES = 2 * 1024  # icons, bullets, rules
MIN_OCR_IMAGE_SIDE = 120
OCR_TIMEOUT_S = 45.0
OCR_CONCURRENCY = 3
DESCRIBE_MIN_SIDE = 200          # smaller pictures are icons / bullets / logos
DESCRIBE_MIN_BYTES = 8 * 1024
REPEATED_ON_PAGES = 2            # the same image (or the same drawing) on this many pages = logo / template
VECTOR_FIGURE_MIN_SHAPES = 12    # curves + diagonal lines that make a page worth rendering
MAX_RENDERED_PAGES = 5
RENDER_MAX_SIDE = 1600
MAX_DESCRIPTION_CHARS = 4000
# Parser guards (security review #50). Uploads are capped at MAX_UPLOAD_BYTES, but a small file can still
# expand (zip bomb) or hold a huge page count, so the parsers get their own limits and an overall deadline.
MAX_PDF_PAGES = 1000
MAX_DOCX_ENTRIES = 5000
MAX_DOCX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024  # declared sizes; zipfile never reads past them
PARSE_TIMEOUT_S = 120.0
_PDFIUM_LOCK = threading.Lock()  # pdfium is not thread-safe

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_DOCX_TEXT_PARTS = re.compile(r"^word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml$")
_OCR_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_C = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
_DGM = "{http://schemas.openxmlformats.org/drawingml/2006/diagram}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_MARK = "\ue000"  # private-use char: placeholder for a figure's position in DOCX text
_MARK_RE = re.compile(_MARK + r"(IMG|CHART|DGM):([^" + _MARK + r"]*)" + _MARK)


@dataclass
class ExtractionReport:
    kind: str = "unknown"                     # pdf | docx | doc | text | unknown
    checksum: str = ""                        # sha256 of the uploaded bytes
    pages: int = 0
    pages_with_text: int = 0
    retried_pages: List[int] = field(default_factory=list)       # 1-based; retried in layout mode
    image_only_pages: List[int] = field(default_factory=list)     # no text layer, images present
    unreadable_pages: List[int] = field(default_factory=list)    # still no text after every method
    images_found: int = 0
    images_ocr: int = 0
    ocr_failed: int = 0
    ocr_chars: int = 0
    diagrams_described: int = 0               # pictures / rendered pages described by the vision model
    pages_rendered: int = 0                   # PDF pages with vector-drawn figures, rendered for description
    charts_read: int = 0                      # DOCX charts and SmartArt read from their XML
    images_skipped: int = 0                   # logos, icons, photos, repeats (filtered, or the model said SKIP)
    images_over_limit: int = 0                # worth reading but past the per-file cap
    coverage: Optional[float] = None          # DOCX: share of the file's words present in the text
    recovered_chars: int = 0                  # text the verification pass added back
    chars: int = 0
    warnings: List[str] = field(default_factory=list)
    complete: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class OcrImage:
    where: str        # "page 3" / "word/media/image1.png" (no content)
    data: bytes
    mime: str
    order: int        # slot in Extraction.parts the text goes into (PDF: page index; DOCX: 0)
    mode: str = "ocr"  # ocr (transcribe) | describe (a figure) | describe_page (figures on a rendered page)
    marker: str = ""  # DOCX: placeholder in the text this result replaces


@dataclass
class Extraction:
    text: str
    report: ExtractionReport
    ocr_images: List[OcrImage] = field(default_factory=list)
    # PDF: text per page, so OCR text lands on its own page; other kinds use a single slot. DOCX parts keep
    # figure placeholders (_MARK...) that the vision results replace; .text never contains them.
    parts: List[str] = field(default_factory=list)


def _strip_marks(text: str) -> str:
    text = _MARK_RE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _image_size(data: bytes) -> Optional[Tuple[int, int]]:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        return None


def _alnum(text: str) -> int:
    return sum(1 for c in text if c.isalnum())


def _words(text: str) -> Counter:
    return Counter(w.lower() for w in _WORD_RE.findall(text))


def _coverage(truth: Counter, got: Counter) -> float:
    total = sum(truth.values())
    if not total:
        return 1.0
    return sum(min(n, got.get(w, 0)) for w, n in truth.items()) / total


def _norm(text: str) -> str:
    return " ".join(text.split()).lower()


# ── PDF ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _page_draws_text(page: Any) -> bool:
    try:
        contents = page.get_contents()
        data = contents.get_data() if contents is not None else b""
    except Exception:
        return False
    return bool(re.search(rb"(?:\)|\]|>)\s*(?:Tj|TJ|'|\")", data))


def _page_images(page: Any, page_no: int, budget: int, min_side: int = MIN_OCR_IMAGE_SIDE,
                 min_bytes: int = MIN_OCR_IMAGE_BYTES) -> Tuple[List[OcrImage], int]:
    """Images on a page worth sending to the vision model (big enough, a format it takes).
    Returns (images, images seen)."""
    out: List[OcrImage] = []
    try:
        images = list(page.images)
    except Exception as e:  # pypdf needs Pillow to decode images; a broken image must not fail the upload
        logger.info("pdf page %s: images not readable (%s)", page_no, type(e).__name__)
        return out, 0
    for img in images:
        if len(out) >= budget:
            break
        try:
            data = img.data
            ext = (img.name.rsplit(".", 1)[-1] if "." in img.name else "png").lower()
            pil = getattr(img, "image", None)
            if pil is not None:
                w, h = pil.size
                if min(w, h) < min_side:
                    continue
                if ext not in _OCR_MIME:  # tiff, jp2, ... -> re-encode as PNG
                    buf = io.BytesIO()
                    pil.convert("RGB").save(buf, format="PNG")
                    data, ext = buf.getvalue(), "png"
        except Exception:
            continue
        if not (min_bytes <= len(data) <= MAX_OCR_IMAGE_BYTES) or ext not in _OCR_MIME:
            continue
        out.append(OcrImage(where=f"page {page_no}", data=data, mime=_OCR_MIME[ext], order=page_no - 1))
    return out, len(images)


def _num(x: Any) -> Optional[float]:
    try:
        return float(x)
    except Exception:
        return None


def _vector_shapes(page: Any, reader: Any) -> Tuple[int, int, int]:
    """(curves, diagonal lines, rectangles) drawn on a page, including form XObjects two levels deep.
    Diagrams and charts have curves and slanted lines (arrows, connectors, pie slices); tables only have straight
    horizontal/vertical rules, and text is drawn with fonts, not paths."""
    from pypdf.generic import ContentStream

    curves = diagonals = rects = 0

    def walk(stream: Any, resources: Any, depth: int) -> None:
        nonlocal curves, diagonals, rects
        try:
            ops = ContentStream(stream, reader).operations
        except Exception:
            return
        cur: Optional[Tuple[float, float]] = None
        for operands, op in ops:
            if op in (b"c", b"v", b"y"):
                curves += 1
                if len(operands) >= 2:
                    cur = (_num(operands[-2]) or 0.0, _num(operands[-1]) or 0.0)
            elif op == b"m" and len(operands) == 2:
                cur = (_num(operands[0]) or 0.0, _num(operands[1]) or 0.0)
            elif op == b"l" and len(operands) == 2:
                x, y = _num(operands[0]) or 0.0, _num(operands[1]) or 0.0
                if cur is not None and abs(x - cur[0]) > 1 and abs(y - cur[1]) > 1:
                    diagonals += 1
                cur = (x, y)
            elif op == b"re":
                rects += 1
            elif op == b"Do" and depth < 2 and operands and resources is not None:
                try:
                    xobj = resources.get("/XObject", {}).get_object().get(operands[0])
                    xobj = xobj.get_object() if xobj is not None else None
                    if xobj is not None and xobj.get("/Subtype") == "/Form":
                        walk(xobj, xobj.get("/Resources", resources), depth + 1)
                except Exception:
                    continue

    try:
        contents = page.get_contents()
        if contents is not None:
            res = page.get("/Resources")
            walk(contents, res.get_object() if res is not None else None, 0)
    except Exception:
        pass
    return curves, diagonals, rects


def _render_pages(file_bytes: bytes, page_numbers: List[int]) -> Dict[int, bytes]:
    """PNG of each requested page (1-based), longest side <= RENDER_MAX_SIDE. Missing on failure."""
    out: Dict[int, bytes] = {}
    if not page_numbers:
        return out
    try:
        import pypdfium2 as pdfium
    except ImportError:  # pragma: no cover
        logger.warning("pypdfium2 not installed: vector diagrams can't be rendered")
        return out
    with _PDFIUM_LOCK:
        try:
            pdf = pdfium.PdfDocument(file_bytes)
        except Exception as e:
            logger.info("pdf render: open failed (%s)", type(e).__name__)
            return out
        try:
            for no in page_numbers:
                try:
                    page = pdf[no - 1]
                    w, h = page.get_size()
                    scale = min(2.0, RENDER_MAX_SIDE / max(w, h, 1.0))
                    pil = page.render(scale=scale).to_pil()
                    buf = io.BytesIO()
                    pil.convert("RGB").save(buf, format="PNG", optimize=True)
                    out[no] = buf.getvalue()
                    page.close()
                except Exception as e:
                    logger.info("pdf render: page %s failed (%s)", no, type(e).__name__)
        finally:
            pdf.close()
    return out


def _extract_pdf(file_bytes: bytes, report: ExtractionReport, want_images: bool, describe: bool = False) -> Extraction:
    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(file_bytes))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            report.warnings.append("encrypted")
            report.complete = False
            return Extraction("", report)
    report.pages = len(reader.pages)
    if report.pages > MAX_PDF_PAGES:
        report.warnings.append(f"PDF has {report.pages} pages; the limit is {MAX_PDF_PAGES}")
        report.complete = False
        return Extraction("", report)
    parts: List[str] = []
    images: List[OcrImage] = []
    figures: List[OcrImage] = []                       # describe candidates (pages that have text)
    shapes: Dict[int, Tuple[int, int, int]] = {}       # page -> vector drawing signature
    for i, page in enumerate(reader.pages):
        no = i + 1
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        if _alnum(text) < MIN_PAGE_CHARS:
            # verification: the default mode can drop text in odd layouts (columns, rotated or form text)
            try:
                layout = page.extract_text(extraction_mode="layout") or ""
            except Exception:
                layout = ""
            if _alnum(layout) > _alnum(text):
                report.retried_pages.append(no)
                text = "\n".join(line.rstrip() for line in layout.splitlines()).strip("\n")
        if _alnum(text) >= MIN_PAGE_CHARS:
            report.pages_with_text += 1
        elif _alnum(text) == 0:
            # with OCR off the images are still counted, so the page is reported as unread
            found, seen = _page_images(page, no, MAX_OCR_IMAGES - len(images) if want_images else 0)
            report.images_found += seen
            if found:
                report.image_only_pages.append(no)
                images.extend(found)
            elif _page_draws_text(page):
                report.unreadable_pages.append(no)
                report.warnings.append(f"page {no}: text could not be decoded (font has no Unicode map)")
            elif seen:
                report.unreadable_pages.append(no)
            parts.append(text.strip())
            continue
        else:
            report.pages_with_text += 1  # short page (a title page, a sign-off): kept as is
        parts.append(text.strip())
        if describe:
            found, seen = _page_images(page, no, MAX_OCR_IMAGES, DESCRIBE_MIN_SIDE, DESCRIBE_MIN_BYTES)
            report.images_found += seen
            report.images_skipped += seen - len(found)
            for f in found:
                f.mode = "describe"
            figures.extend(found)
            c, d, r = _vector_shapes(page, reader)
            if c + d >= VECTOR_FIGURE_MIN_SHAPES:
                shapes[no] = (c, d, r)
        else:
            try:
                report.images_found += len(page.images)
            except Exception:
                pass
    if report.unreadable_pages:
        report.complete = False

    if describe:
        # the same picture on several pages is a logo / watermark / letterhead
        pages_of: Dict[str, set] = {}
        for f in figures:
            pages_of.setdefault(hashlib.sha256(f.data).hexdigest(), set()).add(f.order)
        kept, seen_hash = [], set()
        for f in figures:
            h = hashlib.sha256(f.data).hexdigest()
            if len(pages_of[h]) >= REPEATED_ON_PAGES or h in seen_hash:
                report.images_skipped += 1
                continue
            seen_hash.add(h)
            kept.append(f)
        # the same drawing on several pages is template decoration (rounded boxes, page borders)
        sig_pages = Counter(shapes.values())
        render = [no for no, sig in sorted(shapes.items()) if sig_pages[sig] < REPEATED_ON_PAGES]
        if len(render) > MAX_RENDERED_PAGES:
            report.images_over_limit += len(render) - MAX_RENDERED_PAGES
            render = render[:MAX_RENDERED_PAGES]
        rendered = _render_pages(file_bytes, render)
        report.pages_rendered = len(rendered)
        page_figs = [OcrImage(where=f"page {no}", data=png, mime="image/png", order=no - 1, mode="describe_page")
                     for no, png in sorted(rendered.items())]
        # a rendered page already shows its embedded pictures
        kept = [f for f in kept if (f.order + 1) not in rendered]
        candidates = sorted(page_figs + kept, key=lambda f: f.order)
        room = max(0, MAX_OCR_IMAGES - len(images))
        report.images_over_limit += max(0, len(candidates) - room)
        images.extend(candidates[:room])
    text = "\n\n".join(p for p in parts if p)
    return Extraction(text, report, images, parts)


def extract_text_from_pdf(file_bytes: bytes) -> str:
    return _extract_pdf(file_bytes, ExtractionReport(kind="pdf"), want_images=False).text


# ── DOCX ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _xml_parser() -> Any:
    from lxml import etree

    return etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, remove_comments=True)


def _figure_marks(element: Any, part: Any, with_images: bool) -> List[str]:
    """Placeholders for the pictures, charts and SmartArt anchored in a paragraph, in order."""
    marks: List[str] = []
    for node in element.iter(_A + "blip", _C + "chart", _DGM + "relIds"):
        if node.tag == _A + "blip":
            kind, rid = "IMG", node.get(_R + "embed")
            if not with_images:
                continue
        elif node.tag == _C + "chart":
            kind, rid = "CHART", node.get(_R + "id")
        else:
            kind, rid = "DGM", node.get(_R + "dm")
        try:
            target = part.related_parts[rid].partname.lstrip("/")
        except Exception:
            continue
        marks.append(f"{_MARK}{kind}:{target}{_MARK}")
    return marks


def _docx_ordered_text(file_bytes: bytes) -> str:
    """python-docx pass: headers, body (paragraphs and tables in document order), footers. Figures in the body get
    placeholders (_MARK...) where they sit; header/footer pictures (logos) don't."""
    import docx  # lazy: see the note at the top of this module
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(io.BytesIO(file_bytes))
    lines: List[str] = []

    def table_lines(tbl: Any, part: Any, body: bool) -> None:
        for row in tbl.rows:
            cells, prev = [], None
            for cell in row.cells:
                if cell._tc is prev:  # merged cells repeat
                    continue
                prev = cell._tc
                cells.append(" ".join(p.text for p in cell.paragraphs).strip())
                for p in cell.paragraphs:
                    lines.extend(_figure_marks(p._p, part, body))
                for inner in cell.tables:
                    table_lines(inner, part, body)
            if any(cells):
                lines.append(" | ".join(c for c in cells if c))

    def block_lines(container: Any, parent: Any, part: Any, body: bool) -> None:
        for child in container.iterchildren():
            if child.tag == _W + "p":
                lines.append(Paragraph(child, parent).text)
                lines.extend(_figure_marks(child, part, body))
            elif child.tag == _W + "tbl":
                table_lines(Table(child, parent), part, body)

    seen_parts = set()
    for section in d.sections:
        hdr = section.header
        if not hdr.is_linked_to_previous and id(hdr.part) not in seen_parts:
            seen_parts.add(id(hdr.part))
            block_lines(hdr._element, hdr, hdr.part, False)
    block_lines(d.element.body, d, d.part, True)
    for section in d.sections:
        ftr = section.footer
        if not ftr.is_linked_to_previous and id(ftr.part) not in seen_parts:
            seen_parts.add(id(ftr.part))
            block_lines(ftr._element, ftr, ftr.part, False)
    return "\n".join(lines)


def _docx_xml_paragraphs(zf: zipfile.ZipFile) -> List[str]:
    """Ground truth: every text run in the file, grouped by its innermost paragraph (text boxes included)."""
    from lxml import etree

    parser = _xml_parser()
    names = sorted(n for n in zf.namelist() if _DOCX_TEXT_PARTS.match(n))
    names.sort(key=lambda n: (0 if "header" in n else 2 if "footer" in n else 1))
    out: List[str] = []
    for name in names:
        root = etree.fromstring(zf.read(name), parser)
        for p in root.iter(_W + "p"):
            runs = []
            for node in p.iter(_W + "t", _W + "tab", _W + "br"):
                inner = next(node.iterancestors(_W + "p"), None)
                if inner is not p:
                    continue  # belongs to a nested paragraph (text box), counted there
                runs.append(node.text or "" if node.tag == _W + "t" else " ")
            text = "".join(runs).strip()
            if text:
                out.append(text)
    return out


def _chart_text(xml: bytes) -> str:
    """A DOCX chart as text: title, then each series with its category=value pairs."""
    from lxml import etree

    root = etree.fromstring(xml, _xml_parser())
    title_el = root.find(f".//{_C}title")
    title = "".join(t.text or "" for t in title_el.iter(_A + "t")).strip() if title_el is not None else ""
    series = []
    for ser in root.iter(_C + "ser"):
        tx = ser.find(f"{_C}tx")
        name = " ".join((v.text or "").strip() for v in tx.iter(_C + "v")) if tx is not None else ""
        cat_el, val_el = ser.find(f"{_C}cat"), ser.find(f"{_C}val")
        cats = [(v.text or "").strip() for v in cat_el.iter(_C + "v")] if cat_el is not None else []
        vals = [(v.text or "").strip() for v in val_el.iter(_C + "v")] if val_el is not None else []
        if not vals:  # scatter / bubble charts
            for tag in ("xVal", "yVal"):
                el = ser.find(f"{_C}{tag}")
                if el is not None:
                    vals = [(v.text or "").strip() for v in el.iter(_C + "v")]
        pairs = [f"{c}={v}" for c, v in zip(cats, vals)] if cats else vals
        series.append(f"{name or 'series'}: {', '.join(pairs[:60])}")
    body = "; ".join(series)
    return f"Chart: {title}. {body}".strip() if title else f"Chart: {body}".strip()


def _smartart_text(xml: bytes) -> str:
    from lxml import etree

    root = etree.fromstring(xml, _xml_parser())
    items = []
    for pt in root.iter(_DGM + "pt"):
        t = "".join(x.text or "" for x in pt.iter(_A + "t")).strip()
        if t:
            items.append(t)
    return f"Diagram: {' -> '.join(items)}" if items else ""


def _docx_media(zf: zipfile.ZipFile) -> List[Tuple[str, bytes]]:
    out = []
    for name in sorted(zf.namelist()):
        if name.startswith("word/media/"):
            try:
                out.append((name, zf.read(name)))
            except Exception:
                continue
    return out


def _docx_too_large(zf: zipfile.ZipFile) -> Optional[str]:
    infos = zf.infolist()
    if len(infos) > MAX_DOCX_ENTRIES:
        return f"DOCX has {len(infos)} parts; the limit is {MAX_DOCX_ENTRIES}"
    if sum(i.file_size for i in infos) > MAX_DOCX_UNCOMPRESSED_BYTES:
        return f"DOCX expands past {MAX_DOCX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB"
    return None


def _extract_docx(file_bytes: bytes, report: ExtractionReport, want_images: bool, describe: bool = False) -> Extraction:
    zf = zipfile.ZipFile(io.BytesIO(file_bytes))
    too_large = _docx_too_large(zf)
    if too_large:
        report.warnings.append(too_large)
        report.complete = False
        return Extraction("", report)
    try:
        marked = _docx_ordered_text(file_bytes)
    except Exception as e:
        report.warnings.append(f"structured pass failed ({type(e).__name__})")
        marked = ""
    text = _strip_marks(marked)
    truth_paras = _docx_xml_paragraphs(zf)
    truth = _words("\n".join(truth_paras))
    cov = _coverage(truth, _words(text))
    if cov < 1.0:
        # add back the paragraphs the first pass missed (text boxes, content controls, nested tables, ...)
        have = _norm(text)
        missing = [p for p in truth_paras if _norm(p) not in have]
        if missing:
            added = "\n".join(missing)
            report.recovered_chars += len(added)
            text = (text + "\n" + added).strip()
            marked = (marked + "\n" + added).strip()
            cov = _coverage(truth, _words(text))
    if cov < DOCX_MIN_COVERAGE:
        raw = "\n".join(truth_paras)
        report.warnings.append("used raw document text (structured pass missed words)")
        report.recovered_chars += max(0, len(raw) - len(text))
        text, cov = raw, _coverage(truth, _words(raw))
        marked = raw
    report.coverage = round(cov, 4)

    # charts and SmartArt: their content is in XML, so it's read here, at the figure's place (or at the end)
    names = set(zf.namelist())
    placed = set()

    def figure_xml(m: "re.Match[str]") -> str:
        kind, target = m.group(1), m.group(2)
        if kind == "IMG":
            return m.group(0)
        placed.add(target)
        try:
            t = _chart_text(zf.read(target)) if kind == "CHART" else _smartart_text(zf.read(target))
        except Exception:
            report.warnings.append(f"{'chart' if kind == 'CHART' else 'diagram'} could not be read")
            return ""
        if t:
            report.charts_read += 1
            return f"[{t}]"
        return ""

    marked = _MARK_RE.sub(figure_xml, marked)
    extra = []
    for name in sorted(names):
        if name in placed:
            continue
        try:
            if re.match(r"^word/charts/chart\d+\.xml$", name):
                t = _chart_text(zf.read(name))
            elif re.match(r"^word/diagrams/data\d+\.xml$", name):
                t = _smartart_text(zf.read(name))
            else:
                continue
        except Exception:
            continue
        if t:
            report.charts_read += 1
            extra.append(f"[{t}]")
    if extra:
        marked = (marked + "\n" + "\n".join(extra)).strip()

    images: List[OcrImage] = []
    media = _docx_media(zf)
    report.images_found = len(media)
    if want_images and media and _alnum(text) < THIN_DOC_CHARS:
        for i, (name, data) in enumerate(media):
            ext = name.rsplit(".", 1)[-1].lower()
            if ext not in _OCR_MIME or not (MIN_OCR_IMAGE_BYTES <= len(data) <= MAX_OCR_IMAGE_BYTES):
                continue
            mark = f"{_MARK}IMG:{name}{_MARK}"
            images.append(OcrImage(where=name, data=data, mime=_OCR_MIME[ext], order=0,
                                   marker=mark if mark in marked else ""))
            if len(images) >= MAX_OCR_IMAGES:
                break
    elif want_images and describe and media:
        data_of = dict(media)
        order = [m.group(2) for m in _MARK_RE.finditer(marked) if m.group(1) == "IMG"]
        if not order:  # raw fallback lost positions: body pictures in file order, appended at the end
            order = [n for n, _ in media]
        seen, vector = set(), 0
        for name in order:
            if name in seen or name not in data_of:
                continue
            seen.add(name)
            data = data_of[name]
            ext = name.rsplit(".", 1)[-1].lower()
            if ext in ("emf", "wmf"):
                vector += 1
                continue
            size = _image_size(data)
            if (ext not in _OCR_MIME or not (DESCRIBE_MIN_BYTES <= len(data) <= MAX_OCR_IMAGE_BYTES)
                    or size is None or min(size) < DESCRIBE_MIN_SIDE):
                report.images_skipped += 1
                continue
            if len(images) >= MAX_OCR_IMAGES:
                report.images_over_limit += 1
                continue
            mark = f"{_MARK}IMG:{name}{_MARK}"
            images.append(OcrImage(where=name, data=data, mime=_OCR_MIME[ext], order=0, mode="describe",
                                   marker=mark if mark in marked else ""))
        report.images_skipped += len(media) - len(seen)  # header/footer logos, unreferenced media
        if vector:
            report.warnings.append(f"{vector} vector picture(s) (EMF/WMF) not read; paste them as PNG or export to PDF")
    return Extraction(_strip_marks(marked), report, images, [marked])


def extract_text_from_docx(file_bytes: bytes) -> str:
    return _extract_docx(file_bytes, ExtractionReport(kind="docx"), want_images=False).text


# ── plain text / legacy .doc ─────────────────────────────────────────────────────────────────────────────────

def _decode_text(data: bytes, report: ExtractionReport) -> str:
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(enc, errors="replace").strip()
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError:
        pass
    if data[:2000].count(b"\x00") > len(data[:2000]) // 4:
        return data.decode("utf-16-le", errors="replace").replace("\x00", "").strip()
    bad = data.decode("utf-8", errors="replace").count("�")
    report.warnings.append(f"not UTF-8; read as cp1252 ({bad} undecodable bytes)")
    return data.decode("cp1252", errors="replace").strip()


def _legacy_doc_text(data: bytes) -> str:
    """Old binary .doc: no parser here. Take runs of readable text (UTF-16LE or 8-bit), whichever is larger."""
    u16 = re.findall(r"[\w .,;:!?@()/&+\-'\"%#]{6,}", data.decode("utf-16-le", errors="ignore"))
    b8 = re.findall(rb"[\x20-\x7e]{6,}", data)
    a = "\n".join(s.strip() for s in u16 if _alnum(s) >= 4)
    b = "\n".join(s.decode("ascii").strip() for s in b8 if _alnum(s.decode("ascii")) >= 4)
    return a if _alnum(a) >= _alnum(b) else b


# ── entry points ───────────────────────────────────────────────────────────────────────────────────────────────

def _kind(data: bytes, filename: Optional[str]) -> str:
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                if "word/document.xml" in zf.namelist():
                    return "docx"
        except zipfile.BadZipFile:
            pass
        return "unknown"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":  # OLE2: legacy Word .doc
        return "doc"
    name = (filename or "").lower()
    if name.endswith(".pdf") or name.endswith(".docx"):
        return "unknown"  # the name says PDF/DOCX but the bytes don't
    return "text"


def extract_document(data: bytes, filename: Optional[str] = None, want_images: bool = True,
                     describe: bool = False) -> Extraction:
    """Extract and verify (sync, CPU-bound). The kind comes from the bytes, not the file name.
    want_images: collect image-only content for OCR. describe: also collect figures to describe (knowledge docs)."""
    report = ExtractionReport(checksum=hashlib.sha256(data or b"").hexdigest())
    if not data:
        report.complete = False
        report.warnings.append("empty file")
        return Extraction("", report)
    report.kind = _kind(data, filename)
    if report.kind == "pdf":
        ex = _extract_pdf(data, report, want_images, describe)
    elif report.kind == "docx":
        ex = _extract_docx(data, report, want_images, describe)
    elif report.kind == "doc":
        report.warnings.append("legacy .doc: only plain text runs were recovered; save as .docx or PDF for a full read")
        report.complete = False
        t = _legacy_doc_text(data)
        ex = Extraction(t, report, parts=[t])
    elif report.kind == "text":
        t = _decode_text(data, report)
        ex = Extraction(t, report, parts=[t])
    else:
        report.warnings.append("unsupported file type")
        report.complete = False
        ex = Extraction("", report)
    report.chars = len(ex.text)
    return ex


def extract_text_from_bytes(data: bytes) -> str:
    """Text of a stored original whose name isn't known (ingestion re-extract). "" when nothing usable is found."""
    return extract_pages_from_bytes(data)[0]


def extract_pages_from_bytes(data: bytes) -> Tuple[str, List[str]]:
    """(text, per-page text). Pages are filled for PDFs only (1-based by position), so chunks can cite a page."""
    try:
        ex = extract_document(data, want_images=False)
    except Exception:
        return "", []
    if ex.report.kind not in ("pdf", "docx", "doc", "text"):
        return "", []
    pages = [_strip_marks(p) for p in ex.parts] if ex.report.kind == "pdf" else []
    return ex.text, pages


# ── vision model: OCR and figure descriptions ──────────────────────────────────────────────────────────────────

_OCR_PROMPT = (
    "Transcribe all text in this image exactly as written, in reading order. Keep line breaks. "
    "Output only the transcribed text, with no commentary. If the image has no text, output nothing."
)

_DESCRIBE_PROMPT = (
    "This image is from a document someone uploaded to prepare for job interviews. If it is a diagram, flowchart, "
    "architecture drawing, chart, table or a screenshot with real content, describe it so that someone who cannot "
    "see it gets the same information. Start with its kind (Diagram:, Chart:, Table: or Screenshot:). Copy every "
    "label and piece of text exactly. Then describe the structure: the components, how they connect (write A -> B), "
    "the order of steps, and any values, axes or trends. Be concise and factual and don't add anything that isn't "
    "shown. If it is only a photo, logo, icon, signature or decoration, reply with exactly: SKIP"
)

_DESCRIBE_PAGE_PROMPT = (
    "This is a whole page from a document someone uploaded to prepare for job interviews. The page's running text "
    "has already been captured, so ignore the paragraphs. Describe only the figures on the page (diagrams, "
    "flowcharts, architecture drawings, charts): for each, start with its kind (Diagram: or Chart:), copy every "
    "label exactly, then describe the structure: the components, how they connect (write A -> B), the order of "
    "steps, and any values, axes or trends. Be concise and factual. If the page has no such figure (only text, "
    "a table, borders or decoration), reply with exactly: SKIP"
)

_PROMPTS = {"ocr": _OCR_PROMPT, "describe": _DESCRIBE_PROMPT, "describe_page": _DESCRIBE_PAGE_PROMPT}


async def _ocr_one(img: OcrImage, model: Optional[str]) -> str:
    from app.services.screenshot_service import _pick_vision_model

    prompt = _PROMPTS.get(img.mode, _OCR_PROMPT)
    provider, vision_model, client = _pick_vision_model(model)
    if provider == "openai":
        b64 = base64.b64encode(img.data).decode("ascii")
        resp = await client.chat.completions.create(
            model=vision_model,
            temperature=0,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{img.mime};base64,{b64}"}},
            ]}],
        )
        return (resp.choices[0].message.content or "").strip()
    from google.genai import types

    resp = await asyncio.to_thread(
        lambda: client.models.generate_content(
            model=vision_model,
            contents=[types.Part.from_bytes(data=img.data, mime_type=img.mime), prompt],
            config=types.GenerateContentConfig(temperature=0, thinking_config=types.ThinkingConfig(thinking_budget=0)),
        )
    )
    return (resp.text or "").strip()


async def ocr_images(images: List[OcrImage], model: Optional[str] = None) -> List[Optional[str]]:
    """Send each image to the vision model; None for one that failed or timed out. Logs sizes and outcomes only."""
    sem = asyncio.Semaphore(OCR_CONCURRENCY)

    async def run(img: OcrImage) -> Optional[str]:
        async with sem:
            try:
                return await asyncio.wait_for(_ocr_one(img, model), OCR_TIMEOUT_S)
            except Exception as e:
                logger.warning("vision %s failed for %s (%d bytes): %s", img.mode, img.where, len(img.data),
                               type(e).__name__)
                return None

    return list(await asyncio.gather(*(run(i) for i in images)))


def _is_skip(text: str) -> bool:
    t = text.strip().strip(".").strip("`").strip().upper()
    return t == "SKIP" or (t.startswith("SKIP") and len(t) < 12)


def _figure_block(img: OcrImage, text: str, kind: str) -> str:
    text = text.strip()
    if len(text) > MAX_DESCRIPTION_CHARS:
        text = text[:MAX_DESCRIPTION_CHARS].rsplit(" ", 1)[0] + " ..."
    where = f", page {img.order + 1}" if kind == "pdf" else ""
    return f"[Figure{where}] {text}"


async def extract_document_verified(data: bytes, filename: Optional[str] = None, ocr: bool = True,
                                    ocr_model: Optional[str] = None, describe: bool = False) -> Extraction:
    """Extract, verify against the file, re-extract what was missed, OCR image-only content and (describe=True)
    describe the diagrams, charts and screenshots in it."""
    from app.services.cpu_pool import run_cpu_bound
    # Deadline for the CPU-bound parse. On timeout the request is answered (read_upload_text reports the file as
    # unreadable); the worker thread can't be killed and finishes on its own.
    ex = await asyncio.wait_for(run_cpu_bound(extract_document, data, filename, ocr, describe and ocr),
                                PARSE_TIMEOUT_S)
    rep = ex.report
    parts = list(ex.parts) or [ex.text]
    if ex.ocr_images and ocr:
        results = await ocr_images(ex.ocr_images, ocr_model)
        for img, text in zip(ex.ocr_images, results):
            describing = img.mode != "ocr"
            if text is None:
                rep.ocr_failed += 1
                if img.marker:
                    parts[0] = parts[0].replace(img.marker, "", 1)
                continue
            if describing:
                if _is_skip(text) or not text.strip():
                    rep.images_skipped += 1
                    text = ""
                else:
                    rep.diagrams_described += 1
                    text = _figure_block(img, text, rep.kind)
            else:
                rep.images_ocr += 1
                rep.ocr_chars += len(text)
            slot = img.order if rep.kind == "pdf" and img.order < len(parts) else len(parts) - 1
            if img.marker and img.marker in parts[slot]:
                parts[slot] = parts[slot].replace(img.marker, text, 1)
            elif text:
                parts[slot] = (parts[slot] + "\n" + text).strip() if parts[slot] else text
        if rep.kind == "pdf":
            still_empty = [i + 1 for i, p in enumerate(parts) if not p.strip() and (i + 1) in rep.image_only_pages]
            if still_empty:
                rep.unreadable_pages = sorted(set(rep.unreadable_pages) | set(still_empty))
            rep.pages_with_text = sum(1 for p in parts if p.strip())
        ex.text = "\n\n".join(_strip_marks(p) for p in parts if p.strip()) if rep.kind == "pdf" else _strip_marks(parts[-1])
    elif ex.ocr_images:
        rep.warnings.append(f"{len(ex.ocr_images)} image(s) with text not read (OCR off)")
    if rep.ocr_failed:
        rep.warnings.append(f"{rep.ocr_failed} image(s) could not be read by the vision model")
    if rep.images_over_limit:
        rep.warnings.append(f"{rep.images_over_limit} more figure(s) not read (limit {MAX_OCR_IMAGES} per file)")
    if rep.unreadable_pages or rep.ocr_failed or rep.images_over_limit or (ex.ocr_images and not ocr):
        rep.complete = False
    rep.chars = len(ex.text)
    return ex


async def read_upload_text(data: bytes, filename: str, source_type: str) -> Tuple[str, Dict[str, Any]]:
    """Upload endpoints: verified text plus the report (counts only). Never raises for a bad file; an unreadable
    file gets a placeholder text and a report that says so. Knowledge documents also get their figures described;
    resumes don't (their pictures are photos and logos), except image-only pages, which are OCR'd."""
    from app.core.config import settings

    ocr = bool(getattr(settings, "DOCUMENT_OCR_ENABLED", True))
    describe = ocr and source_type == "knowledge" and bool(getattr(settings, "DOCUMENT_DESCRIBE_FIGURES", True))
    try:
        ex = await extract_document_verified(
            data, filename, ocr=ocr, ocr_model=getattr(settings, "DOCUMENT_OCR_MODEL", "") or "luna",
            describe=describe,
        )
        text, rep = ex.text, ex.report
    except Exception as e:
        rep = ExtractionReport(checksum=hashlib.sha256(data or b"").hexdigest(), complete=False,
                               warnings=[f"extraction failed ({type(e).__name__})"])
        text = ""
    _record(source_type, rep)
    if not text.strip():
        text = f"Uploaded file: {filename}. Text extraction returned no content."
    return text, rep.to_dict()


def _record(source_type: str, rep: ExtractionReport) -> None:
    logger.info(
        "extracted %s kind=%s pages=%d text_pages=%d retried=%d image_pages=%d ocr=%d/%d unreadable=%d "
        "described=%d rendered=%d charts=%d skipped=%d over_limit=%d coverage=%s recovered=%d chars=%d complete=%s",
        source_type, rep.kind, rep.pages, rep.pages_with_text, len(rep.retried_pages), len(rep.image_only_pages),
        rep.images_ocr, rep.images_ocr + rep.ocr_failed, len(rep.unreadable_pages), rep.diagrams_described,
        rep.pages_rendered, rep.charts_read, rep.images_skipped, rep.images_over_limit, rep.coverage,
        rep.recovered_chars, rep.chars, rep.complete,
    )
    try:
        from app.core.telemetry import metrics_registry
        metrics_registry.incr("documents.extracted")
        if rep.retried_pages or rep.recovered_chars:
            metrics_registry.incr("documents.re_extracted")
        if rep.images_ocr:
            metrics_registry.incr("documents.ocr_images", rep.images_ocr)
        if rep.diagrams_described or rep.charts_read:
            metrics_registry.incr("documents.figures_read", rep.diagrams_described + rep.charts_read)
        if not rep.complete:
            metrics_registry.incr("documents.incomplete")
    except Exception:
        pass
