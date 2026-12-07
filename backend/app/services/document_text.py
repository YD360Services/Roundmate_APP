"""Text extraction from uploaded documents (PDF, DOCX, plain text).

One implementation for the upload endpoints and the ingestion worker (LLD #34), so re-indexing from the
stored original yields the same text the upload produced. CPU-bound: async callers should run it in a
thread (asyncio.to_thread) rather than on the event loop.
"""
import io

try:
    import pypdf
except ImportError:  # pragma: no cover
    pypdf = None  # type: ignore[assignment]

try:
    import docx
except ImportError:  # pragma: no cover
    docx = None  # type: ignore[assignment]


def extract_text_from_pdf(file_bytes: bytes) -> str:
    if not pypdf:
        raise ImportError("The 'pypdf' package is not installed. Please run 'pip install pypdf' in your active environment.")
    pdf = pypdf.PdfReader(io.BytesIO(file_bytes))
    text = ""
    for page in pdf.pages:
        text += page.extract_text() or ""
    return text.strip()


def extract_text_from_docx(file_bytes: bytes) -> str:
    if not docx:
        raise ImportError("The 'python-docx' package is not installed. Please run 'pip install python-docx' in your active environment.")
    doc = docx.Document(io.BytesIO(file_bytes))
    text = ""
    for para in doc.paragraphs:
        text += para.text + "\n"
    return text.strip()


def extract_text_from_bytes(data: bytes) -> str:
    """Extract text from a stored original whose file name isn't known, by its leading bytes.
    PDF and DOCX are parsed; anything else is read as UTF-8 text. Returns "" when nothing usable is found."""
    if not data:
        return ""
    if data[:5] == b"%PDF-":
        try:
            return extract_text_from_pdf(data)
        except Exception:
            return ""
    if data[:4] == b"PK\x03\x04":  # zip container: DOCX (other zip formats yield nothing)
        try:
            return extract_text_from_docx(data)
        except Exception:
            return ""
    return data.decode("utf-8", errors="ignore").strip()
