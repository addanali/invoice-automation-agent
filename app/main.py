"""HTTP API for the Invoice Automation Agent."""

from pathlib import Path
import re
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi import Path as PathParameter

from app.database import (
    DuplicateInvoiceError,
    ReviewNotPendingError,
    approve_review,
    get_approved_invoice_summaries,
    get_dashboard_metrics,
    get_pending_reviews,
    get_processing_analytics,
    get_processing_history,
    initialize_database,
    reject_review,
    save_upload_metadata,
)
from app.invoice_pipeline import process_invoice_with_database


UPLOAD_DIR = Path(__file__).resolve().parents[1] / "data" / "uploads"
DATABASE_PATH = UPLOAD_DIR.parent / "invoices.db"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024
PDF_SIGNATURE = b"%PDF-"
ReviewID = Annotated[int, PathParameter(ge=1, le=2**63 - 1)]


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
        try:
            initialize_database(DATABASE_PATH)
            save_upload_metadata(upload_id, original_filename, DATABASE_PATH)
        except Exception:
            raise HTTPException(status_code=500, detail="Could not save upload metadata.") from None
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


@app.post("/invoices/{upload_id}/process")
def process_uploaded_invoice(
    upload_id: str, layout: Literal["classic", "ledger", "letterhead"] | None = None
) -> dict:
    if re.fullmatch(r"[0-9a-fA-F]{32}", upload_id) is None:
        raise HTTPException(status_code=400, detail="Upload ID must contain exactly 32 hexadecimal characters.")

    try:
        upload_dir = UPLOAD_DIR.resolve()
        pdf_path = upload_dir / f"{upload_id.lower()}.pdf"
        # A resolved path that differs from the UUID path is not a direct upload file.
        if pdf_path.resolve(strict=True) != pdf_path or not pdf_path.is_file():
            raise HTTPException(status_code=404, detail="Uploaded PDF not found.")
    except (FileNotFoundError, NotADirectoryError):
        raise HTTPException(status_code=404, detail="Uploaded PDF not found.") from None
    except (OSError, RuntimeError):
        raise HTTPException(status_code=500, detail="Could not access the uploaded PDF.") from None

    try:
        return process_invoice_with_database(pdf_path, DATABASE_PATH, layout=layout, upload_id=upload_id.lower())
    except Exception:
        raise HTTPException(status_code=500, detail="Could not process the uploaded PDF.") from None


@app.get("/invoices")
def list_approved_invoices() -> list[dict]:
    try:
        initialize_database(DATABASE_PATH)
        return get_approved_invoice_summaries(DATABASE_PATH)
    except Exception:
        raise HTTPException(status_code=500, detail="Could not load approved invoices.") from None


@app.get("/invoices/history")
def list_processing_history() -> list[dict]:
    fields = (
        "processing_id", "original_filename", "vendor", "invoice_number", "status",
        "validation_errors", "processing_error", "started_at", "completed_at",
    )
    try:
        initialize_database(DATABASE_PATH)
        history = get_processing_history(DATABASE_PATH)
        return [{field: record[field] for field in fields} for record in history]
    except Exception:
        raise HTTPException(status_code=500, detail="Could not load processing history.") from None


@app.get("/reviews/pending")
def list_pending_reviews() -> list[dict]:
    try:
        initialize_database(DATABASE_PATH)
        return get_pending_reviews(DATABASE_PATH)
    except Exception:
        raise HTTPException(status_code=500, detail="Could not load pending reviews.") from None


@app.post("/reviews/{review_id}/approve")
def approve_pending_review(review_id: ReviewID) -> dict[str, str | int]:
    try:
        initialize_database(DATABASE_PATH)
        database_id = approve_review(review_id, DATABASE_PATH)
    except ReviewNotPendingError:
        raise HTTPException(status_code=404, detail="Pending review not found.") from None
    except DuplicateInvoiceError:
        raise HTTPException(status_code=409, detail="Invoice already exists. The review remains pending.") from None
    except Exception:
        raise HTTPException(status_code=500, detail="Could not approve the review.") from None
    return {"message": "Review approved.", "database_id": database_id}


@app.post("/reviews/{review_id}/reject")
def reject_pending_review(review_id: ReviewID) -> dict[str, str]:
    try:
        initialize_database(DATABASE_PATH)
        reject_review(review_id, DATABASE_PATH)
    except ReviewNotPendingError:
        raise HTTPException(status_code=404, detail="Pending review not found.") from None
    except Exception:
        raise HTTPException(status_code=500, detail="Could not reject the review.") from None
    return {"message": "Review rejected."}


@app.get("/metrics")
def dashboard_metrics() -> dict[str, int]:
    try:
        initialize_database(DATABASE_PATH)
        return get_dashboard_metrics(DATABASE_PATH)
    except Exception:
        raise HTTPException(status_code=500, detail="Could not load dashboard metrics.") from None


@app.get("/metrics/processing")
def processing_analytics() -> dict[str, int | float | None]:
    try:
        initialize_database(DATABASE_PATH)
        return get_processing_analytics(DATABASE_PATH)
    except Exception:
        raise HTTPException(status_code=500, detail="Could not load processing analytics.") from None
