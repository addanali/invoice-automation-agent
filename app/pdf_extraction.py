from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError


def extract_pdf_text(path: str | Path) -> str:
    """Return embedded text in page order.

    Raise OSError if the file cannot be opened or read, and ValueError if
    pypdf cannot parse the document or finds no extractable text.
    """
    try:
        with Path(path).open("rb") as pdf_file:
            reader = PdfReader(pdf_file)
            text = "\n".join(page.extract_text() for page in reader.pages)
    except PyPdfError as error:
        raise ValueError(f"Could not extract text from PDF '{path}': {error}") from error

    if not text.strip():
        raise ValueError(f"PDF '{path}' contains no extractable text")

    return text
