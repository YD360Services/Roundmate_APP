"""LLD #34/#52 without object storage: uploads are extracted, checked against the file itself, re-extracted where
text was missed, and image-only content is read by OCR. Reports carry counts only."""
import asyncio
import io

import docx
import pytest
from docx.oxml import parse_xml
from PIL import Image, ImageDraw

import app.services.document_text as dt


def _text_pdf(pages):
    """Minimal valid PDF, one Helvetica text line per page (an empty string = a blank page)."""
    objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
            3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
    kids = []
    n = 4
    for text in pages:
        stream = (b"BT /F1 12 Tf 72 720 Td (" + text.encode() + b") Tj ET") if text else b""
        objs[n] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        objs[n + 1] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                       b"/Resources << /Font << /F1 3 0 R >> >> >>" % n)
        kids.append(n + 1)
        n += 2
    objs[2] = b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % len(kids)
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = {}
    for i in sorted(objs):
        offsets[i] = out.tell()
        out.write(b"%d 0 obj\n" % i + objs[i] + b"\nendobj\n")
    xref = out.tell()
    size = max(objs) + 1
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % size)
    for i in range(1, size):
        out.write(b"%010d 00000 n \n" % offsets[i])
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref))
    return out.getvalue()


def _scan_image(text="SCANNED RESUME", size=(900, 400)):
    img = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(img)
    for y in range(0, size[1], 7):  # noise so the JPEG isn't tiny
        d.line([(0, y), (size[0], (y * 13) % size[1])], fill=(200, 200, 200))
    d.text((40, 180), text, fill="black")
    return img


def _scanned_pdf(n_pages=1):
    buf = io.BytesIO()
    imgs = [_scan_image(f"PAGE {i + 1}") for i in range(n_pages)]
    imgs[0].save(buf, format="PDF", save_all=True, append_images=imgs[1:], resolution=100)
    return buf.getvalue()


def test_text_pdf_pages_are_verified():
    ex = dt.extract_document(_text_pdf(["Senior engineer who built Kafka pipelines at scale for payments",
                                        "Led the migration from RabbitMQ to Kafka across twelve services"]))
    assert "Kafka pipelines" in ex.text and "twelve services" in ex.text
    r = ex.report
    assert (r.kind, r.pages, r.pages_with_text, r.complete) == ("pdf", 2, 2, True)
    assert not ex.ocr_images and len(r.checksum) == 64


def test_scanned_pdf_page_goes_to_ocr_and_text_lands_on_its_page(monkeypatch):
    seen = []

    async def fake_ocr(img, model):
        seen.append((img.where, img.mime, len(img.data)))
        return f"ocr text for {img.where}"

    monkeypatch.setattr(dt, "_ocr_one", fake_ocr)
    data = _scanned_pdf(2)
    ex = asyncio.run(dt.extract_document_verified(data, "scan.pdf"))
    r = ex.report
    assert r.image_only_pages == [1, 2] and r.images_ocr == 2 and r.ocr_failed == 0
    assert ex.text.index("page 1") < ex.text.index("page 2")
    assert r.pages_with_text == 2 and r.complete and not r.unreadable_pages
    assert all(m == "image/jpeg" for _, m, _ in seen)


def test_failed_ocr_is_reported_not_hidden(monkeypatch):
    async def boom(img, model):
        raise RuntimeError("provider down")

    monkeypatch.setattr(dt, "_ocr_one", boom)
    ex = asyncio.run(dt.extract_document_verified(_scanned_pdf(1), "scan.pdf"))
    r = ex.report
    assert r.ocr_failed == 1 and r.unreadable_pages == [1] and r.complete is False
    assert any("could not be read" in w for w in r.warnings)


def test_ocr_off_reports_the_unread_images():
    ex = asyncio.run(dt.extract_document_verified(_scanned_pdf(1), "scan.pdf", ocr=False))
    assert ex.text == "" and ex.report.complete is False and ex.report.unreadable_pages == [1]


def test_mixed_pdf_only_ocrs_the_image_page(monkeypatch):
    calls = []

    async def fake_ocr(img, model):
        calls.append(img.where)
        return "certificate of completion"

    monkeypatch.setattr(dt, "_ocr_one", fake_ocr)
    text_page = _text_pdf(["Built a realtime transcription service handling thousands of sessions"])
    # merge a text page and a scanned page
    import pypdf
    w = pypdf.PdfWriter()
    for src in (text_page, _scanned_pdf(1)):
        for p in pypdf.PdfReader(io.BytesIO(src)).pages:
            w.add_page(p)
    buf = io.BytesIO()
    w.write(buf)
    ex = asyncio.run(dt.extract_document_verified(buf.getvalue(), "cv.pdf"))
    assert calls == ["page 2"]
    assert "realtime transcription" in ex.text and "certificate of completion" in ex.text


def _docx_with_hidden_text():
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "Asha Rao | Bengaluru"
    d.add_paragraph("Experience")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Company", "Role"
    t.cell(1, 0).text, t.cell(1, 1).text = "Acme Payments", "Backend Engineer"
    # a content control (w:sdt) at body level: python-docx's paragraph walk never sees it
    d.element.body.insert(0, parse_xml(
        '<w:sdt xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:sdtContent>'
        '<w:p><w:r><w:t>Skills: Kafka, PostgreSQL, Kubernetes</w:t></w:r></w:p></w:sdtContent></w:sdt>'))
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_docx_missed_text_is_found_by_comparing_with_the_file():
    data = _docx_with_hidden_text()
    old_style = "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)
    assert "Kafka" not in old_style and "Acme" not in old_style  # what the previous extractor lost
    ex = dt.extract_document(data, "cv.docx")
    for s in ("Asha Rao", "Experience", "Acme Payments | Backend Engineer", "Skills: Kafka, PostgreSQL"):
        assert s in ex.text
    r = ex.report
    assert r.kind == "docx" and r.coverage == 1.0 and r.recovered_chars > 0 and r.complete


def test_picture_only_docx_is_ocrd(monkeypatch):
    d = docx.Document()
    img = io.BytesIO()
    _scan_image().save(img, format="PNG")
    img.seek(0)
    d.add_picture(img)
    buf = io.BytesIO()
    d.save(buf)

    async def fake_ocr(i, model):
        return "Python developer, 5 years"

    monkeypatch.setattr(dt, "_ocr_one", fake_ocr)
    ex = asyncio.run(dt.extract_document_verified(buf.getvalue(), "cv.docx"))
    assert ex.text == "Python developer, 5 years" and ex.report.images_ocr == 1


def test_docx_with_enough_text_does_not_send_pictures_to_ocr(monkeypatch):
    d = docx.Document()
    d.add_paragraph("Backend engineer. " * 30)
    img = io.BytesIO()
    _scan_image().save(img, format="PNG")
    img.seek(0)
    d.add_picture(img)
    buf = io.BytesIO()
    d.save(buf)

    async def never(i, model):
        raise AssertionError("no OCR expected")

    monkeypatch.setattr(dt, "_ocr_one", never)
    ex = asyncio.run(dt.extract_document_verified(buf.getvalue(), "cv.docx"))
    assert ex.report.images_found == 1 and ex.report.images_ocr == 0 and ex.report.complete


@pytest.mark.parametrize("data,expect", [
    ("Résumé – naïve café".encode("utf-8"), "Résumé – naïve café"),
    ("Résumé".encode("utf-16"), "Résumé"),
    ("Résumé".encode("cp1252"), "Résumé"),
])
def test_plain_text_decoding(data, expect):
    assert dt.extract_document(data, "cv.txt").text == expect


def test_kind_comes_from_bytes_not_name():
    assert dt.extract_document(b"hello", "cv.pdf").report.kind == "unknown"
    assert dt.extract_document(_text_pdf(["Some words here for the page body text"]), "cv.txt").report.kind == "pdf"
    assert dt.extract_text_from_bytes(_docx_with_hidden_text()).count("Kafka") == 1


def test_read_upload_text_never_raises_and_has_no_content_in_report(monkeypatch):
    text, rep = asyncio.run(dt.read_upload_text(b"%PDF-1.4 garbage", "broken.pdf", "resume"))
    assert "Text extraction returned no content" in text and rep["complete"] is False
    text, rep = asyncio.run(dt.read_upload_text(_docx_with_hidden_text(), "cv.docx", "resume"))
    flat = repr(rep)
    assert "Kafka" not in flat and "Asha" not in flat


def test_upload_endpoint_returns_the_report(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app.api.resumes as resumes
    from app.core.deps import get_current_user
    from app.db.database import get_db

    class _U:
        id = __import__("uuid").uuid4()

    class _Repo:
        def __init__(self, db):
            pass

        async def create(self, **kw):
            import datetime
            import types
            return types.SimpleNamespace(id=__import__("uuid").uuid4(), user_id=_U.id, file_name=kw["file_name"],
                                         parsed_content=kw["parsed_content"], is_active=True,
                                         uploaded_at=datetime.datetime.now(datetime.timezone.utc))

    async def _summ(text):
        return {}

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(resumes, "ResumeRepository", _Repo)
    monkeypatch.setattr(resumes, "_summarize", _summ)
    monkeypatch.setattr(resumes, "_enqueue_profile_refresh", _noop)
    import app.services.object_storage as storage
    monkeypatch.setattr(storage, "store_original_upload", _noop)
    app = FastAPI()
    app.include_router(resumes.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: _U()
    app.dependency_overrides[get_db] = lambda: None
    with TestClient(app) as c:
        r = c.post("/api/resumes/upload", files={"file": ("cv.docx", _docx_with_hidden_text())})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "Kafka" in body["parsed_content"] and body["extraction"]["kind"] == "docx"
    assert body["extraction"]["recovered_chars"] > 0


# ── images and diagrams (knowledge documents) ───────────────────────────────────────────────────────────────────

_BODY = "Our payments platform moves events between services using a message broker and stores ledgers"
# an architecture sketch: rounded boxes (curves) joined by slanted arrows
_DIAGRAM = b"".join(
    b"%d 500 m %d 520 %d 540 %d 560 c S " % (x, x + 10, x + 20, x + 30) for x in range(50, 450, 40)
) + b"".join(b"%d 400 m %d 300 l S " % (x, x + 25) for x in range(60, 260, 40))
_TABLE = b"".join(b"50 %d 400 20 re S " % y for y in range(300, 700, 20)) + b"50 300 m 50 700 l S 450 300 m 450 700 l S "


def _pdf_with_drawings(pages):
    """pages: list of (text, drawing ops)."""
    objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>", 3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
    kids, n = [], 4
    for text, ops in pages:
        stream = b"BT /F1 12 Tf 72 720 Td (" + text.encode() + b") Tj ET " + ops
        objs[n] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        objs[n + 1] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                       b"/Resources << /Font << /F1 3 0 R >> >> >>" % n)
        kids.append(n + 1)
        n += 2
    objs[2] = b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % len(kids)
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = {}
    for i in sorted(objs):
        offsets[i] = out.tell()
        out.write(b"%d 0 obj\n" % i + objs[i] + b"\nendobj\n")
    xref, size = out.tell(), max(objs) + 1
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % size)
    for i in range(1, size):
        out.write(b"%010d 00000 n \n" % offsets[i])
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref))
    return out.getvalue()


@pytest.fixture
def vision(monkeypatch):
    calls = []

    def install(reply=lambda img: f"Diagram: API -> Kafka -> Ledger ({img.where})"):
        async def fake(img, model):
            calls.append((img.mode, img.where, img.mime, img.data[:8]))
            return reply(img)

        monkeypatch.setattr(dt, "_ocr_one", fake)
        return calls

    return install


def test_vector_drawn_diagram_page_is_rendered_and_described_on_its_page(vision):
    calls = vision()
    data = _pdf_with_drawings([(_BODY, b""), (_BODY + " and the flow is below", _DIAGRAM), (_BODY, b"")])
    ex = asyncio.run(dt.extract_document_verified(data, "arch.pdf", describe=True))
    r = ex.report
    assert [(m, w) for m, w, _, _ in calls] == [("describe_page", "page 2")]
    assert calls[0][3] == b"\x89PNG\r\n\x1a\n"  # really rendered by pdfium
    assert r.pages_rendered == 1 and r.diagrams_described == 1 and r.complete
    pages = ex.text.split("\n\n")
    assert "[Figure, page 2] Diagram: API -> Kafka -> Ledger" in pages[1]  # on page 2, after its text
    assert "Figure" not in pages[0] and "Figure" not in pages[2]


def test_tables_and_repeated_template_drawings_are_not_rendered(vision):
    calls = vision()
    table = _pdf_with_drawings([(_BODY, _TABLE)])
    template = _pdf_with_drawings([(_BODY, _DIAGRAM), (_BODY, _DIAGRAM), (_BODY, _DIAGRAM)])
    for data in (table, template):
        ex = asyncio.run(dt.extract_document_verified(data, "x.pdf", describe=True))
        assert ex.report.pages_rendered == 0
    assert calls == []


def _add_text_plus_image(writer, img, text=_BODY):
    import pypdf
    buf = io.BytesIO()
    img.save(buf, format="PDF", resolution=100)
    page = writer.add_page(pypdf.PdfReader(io.BytesIO(buf.getvalue())).pages[0])
    page.merge_page(pypdf.PdfReader(io.BytesIO(_text_pdf([text]))).pages[0])


def test_embedded_figure_described_logo_on_every_page_skipped(vision):
    import pypdf
    calls = vision()
    logo = _scan_image("ACME", size=(400, 300))
    w = pypdf.PdfWriter()
    _add_text_plus_image(w, logo)
    _add_text_plus_image(w, _scan_image("Gateway -> Broker", size=(900, 600)))
    _add_text_plus_image(w, logo)
    buf = io.BytesIO()
    w.write(buf)
    ex = asyncio.run(dt.extract_document_verified(buf.getvalue(), "kb.pdf", describe=True))
    assert [(m, wh) for m, wh, _, _ in calls] == [("describe", "page 2")]
    assert ex.report.images_skipped >= 2 and ex.report.diagrams_described == 1
    assert "[Figure, page 2]" in ex.text.split("\n\n")[1]


def test_model_skip_means_nothing_is_inserted(vision):
    vision(lambda img: "SKIP")
    data = _pdf_with_drawings([(_BODY, _DIAGRAM)])
    ex = asyncio.run(dt.extract_document_verified(data, "x.pdf", describe=True))
    assert ex.report.images_skipped == 1 and ex.report.diagrams_described == 0
    assert "Figure" not in ex.text and "SKIP" not in ex.text and ex.report.complete


def test_failed_description_marks_the_file_incomplete(monkeypatch):
    async def boom(img, model):
        raise TimeoutError

    monkeypatch.setattr(dt, "_ocr_one", boom)
    ex = asyncio.run(dt.extract_document_verified(_pdf_with_drawings([(_BODY, _DIAGRAM)]), "x.pdf", describe=True))
    assert ex.report.ocr_failed == 1 and ex.report.complete is False and _BODY in ex.text


def test_without_describe_no_figure_calls(vision):
    calls = vision()
    asyncio.run(dt.extract_document_verified(_pdf_with_drawings([(_BODY, _DIAGRAM)]), "cv.pdf", describe=False))
    assert calls == []


def _png(img):
    b = io.BytesIO()
    img.save(b, format="PNG")
    b.seek(0)
    return b


_CHART = (b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
          b'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart>'
          b'<c:title><c:tx><c:rich><a:p><a:r><a:t>p95 latency (ms)</a:t></a:r></a:p></c:rich></c:tx></c:title>'
          b'<c:plotArea><c:barChart><c:ser><c:tx><c:strRef><c:strCache><c:pt idx="0"><c:v>Before</c:v></c:pt>'
          b'</c:strCache></c:strRef></c:tx><c:cat><c:strRef><c:strCache><c:pt idx="0"><c:v>Search</c:v></c:pt>'
          b'<c:pt idx="1"><c:v>Checkout</c:v></c:pt></c:strCache></c:strRef></c:cat><c:val><c:numRef><c:numCache>'
          b'<c:pt idx="0"><c:v>420</c:v></c:pt><c:pt idx="1"><c:v>380</c:v></c:pt></c:numCache></c:numRef></c:val>'
          b'</c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>')
_SMART = (b'<dgm:dataModel xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
          b'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><dgm:ptLst>'
          b'<dgm:pt modelId="1"><dgm:t><a:p><a:r><a:t>Ingest</a:t></a:r></a:p></dgm:t></dgm:pt>'
          b'<dgm:pt modelId="2"><dgm:t><a:p><a:r><a:t>Transform</a:t></a:r></a:p></dgm:t></dgm:pt>'
          b'<dgm:pt modelId="3"><dgm:t><a:p><a:r><a:t>Serve</a:t></a:r></a:p></dgm:t></dgm:pt>'
          b'</dgm:ptLst></dgm:dataModel>')


def _knowledge_docx(extra_parts=None):
    d = docx.Document()
    d.sections[0].header.paragraphs[0].add_run().add_picture(_png(_scan_image("LOGO", size=(400, 300))))
    d.add_paragraph("System design notes for the payments platform. " * 6)
    d.add_paragraph().add_run().add_picture(_png(_scan_image("API -> Kafka", size=(900, 600))))
    d.add_paragraph("After the diagram: we partition by account id.")
    buf = io.BytesIO()
    d.save(buf)
    if not extra_parts:
        return buf.getvalue()
    import zipfile
    src = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for item in src.infolist():
            z.writestr(item, src.read(item.filename))
        for name, data in extra_parts.items():
            z.writestr(name, data)
    return out.getvalue()


def test_docx_figure_is_described_in_place_and_header_logo_skipped(vision):
    calls = vision(lambda img: "Diagram: API -> Kafka -> Ledger")
    ex = asyncio.run(dt.extract_document_verified(_knowledge_docx(), "notes.docx", describe=True))
    assert [m for m, *_ in calls] == ["describe"]
    t = ex.text
    assert t.index("System design notes") < t.index("[Figure] Diagram: API -> Kafka") < t.index("After the diagram")
    assert "" not in t and ex.report.images_skipped >= 1 and ex.report.diagrams_described == 1


def test_docx_charts_and_smartart_read_from_xml_without_vision(vision):
    calls = vision()
    data = _knowledge_docx({"word/charts/chart1.xml": _CHART, "word/diagrams/data1.xml": _SMART})
    ex = dt.extract_document(data, "notes.docx", want_images=False)
    assert "[Chart: p95 latency (ms). Before: Search=420, Checkout=380]" in ex.text
    assert "[Diagram: Ingest -> Transform -> Serve]" in ex.text
    assert ex.report.charts_read == 2 and calls == []


def test_figures_past_the_limit_are_reported(vision):
    vision()
    # a different drawing on each page (one more connector per page), so none looks like template decoration
    pages = [(f"{_BODY} section {i}", _DIAGRAM + b"".join(b" %d 100 m %d 90 l S" % (k * 5, k * 5 + 30) for k in range(i)))
             for i in range(8)]
    ex = asyncio.run(dt.extract_document_verified(_pdf_with_drawings(pages), "big.pdf", describe=True))
    r = ex.report
    assert r.pages_rendered == dt.MAX_RENDERED_PAGES and r.images_over_limit == 8 - dt.MAX_RENDERED_PAGES
    assert r.complete is False and any("limit" in w for w in r.warnings)


def test_upload_describes_figures_for_knowledge_not_resumes(vision):
    calls = vision()
    data = _pdf_with_drawings([(_BODY, _DIAGRAM)])
    asyncio.run(dt.read_upload_text(data, "cv.pdf", "resume"))
    assert calls == []
    text, rep = asyncio.run(dt.read_upload_text(data, "kb.pdf", "knowledge"))
    assert len(calls) == 1 and rep["diagrams_described"] == 1 and "[Figure, page 1]" in text
