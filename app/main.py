"""HTTP API for the Invoice Automation Agent."""

from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import FastAPI, File, HTTPException, UploadFile


UPLOAD_DIR = Path(__file__).resolve().parents[1] / "data" / "uploads"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024
PDF_SIGNATURE = b"%PDF-"


app = FastAPI(
    title="Invoice Automation Agent",
    description="Automates invoice extraction, validation, and human review.",
    version="0.1.0",
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "healthy", "service": "invoice-automation-agent"}


@app.get("/")
def welcome() -> dict[str, str]:
    return {"message": "Welcome to the Invoice Automation Agent.", "docs": "/docs"}


@app.post("/invoices/upload", status_code=201)
def upload_invoice(file: Annotated[UploadFile, File()]) -> dict[str, str | int]:
    created_path = None
    saved = False
    try:
        with file.file as upload:
            original_filename = file.filename or ""
            if not original_filename.lower().endswith(".pdf"):
                raise HTTPException(status_code=400, detail="File must have a .pdf extension.")

            signature = upload.read(len(PDF_SIGNATURE))
            if signature != PDF_SIGNATURE:
                raise HTTPException(status_code=400, detail="File does not have a PDF signature.")

            upload_id = uuid4().hex
            stored_filename = f"{upload_id}.pdf"
            path = UPLOAD_DIR / stored_filename
            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

            # Exclusive creation prevents an existing upload from being overwritten.
            with path.open("xb") as destination:
                created_path = path
                size_bytes = len(signature)
                destination.write(signature)
                while chunk := upload.read(UPLOAD_CHUNK_BYTES):
                    size_bytes += len(chunk)
                    if size_bytes > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="PDF exceeds the 10 MB upload limit.")
                    destination.write(chunk)
        saved = True
    except OSError:
        raise HTTPException(status_code=500, detail="Could not store the uploaded PDF.") from None
    finally:
        if not saved and created_path is not None:
            try:
                created_path.unlink(missing_ok=True)
            except OSError:
                raise HTTPException(status_code=500, detail="Could not clean up the uploaded PDF.") from None

    return {
        "upload_id": upload_id,
        "original_filename": original_filename,
        "stored_filename": stored_filename,
        "size_bytes": size_bytes,
        "status": "uploaded",
    }
