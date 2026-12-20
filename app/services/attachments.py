"""Decide which email attachments the agent can read, and download them.

Rules for now:
- PDFs up to 1 MB, sent to the model as files.
- Plain text (.txt, .md, .csv) up to 200 KB, sent to the model as text. Text gets a
  smaller limit because every byte is a token: 1 MB of text is ~250K tokens.
- At most 3 files per email.
Anything else is skipped with a reason the agent passes on to the sender.
"""

import logging

import httpx
import pymupdf
import pymupdf4llm

from app.agent.schemas import Document, SkippedFile
from app.services.agentmail_client import get_agentmail

logger = logging.getLogger(__name__)

MAX_PDF_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 200 * 1024
MAX_FILES_PER_EMAIL = 3

TEXT_EXTENSIONS = (".txt", ".md", ".csv")
TEXT_CONTENT_TYPES = {"text/plain", "text/markdown", "text/csv", "text/x-markdown"}

UNSUPPORTED = "only PDF and plain-text files (.txt, .md, .csv) are supported"
TOO_LARGE = {"pdf": "it is larger than the 1 MB limit for PDFs",
             "text": "it is larger than the 200 KB limit for text files"}
MAX_BYTES = {"pdf": MAX_PDF_BYTES, "text": MAX_TEXT_BYTES}


def file_kind(attachment: dict) -> str | None:
    """'pdf', 'text', or None if we don't read this type."""
    filename = (attachment.get("filename") or "").lower()
    content_type = (attachment.get("content_type") or "").split(";")[0].strip().lower()
    if content_type == "application/pdf" or filename.endswith(".pdf"):
        return "pdf"
    if content_type in TEXT_CONTENT_TYPES or filename.endswith(TEXT_EXTENSIONS):
        return "text"
    return None


def split_attachments(
    attachments: list[dict],
) -> tuple[list[tuple[dict, str]], list[SkippedFile]]:
    """Return ((attachment, kind) to read, files to skip with a reason).

    Inline parts are ignored: they are things like logos in an email signature.
    """
    to_read: list[tuple[dict, str]] = []
    skipped: list[SkippedFile] = []
    for att in attachments:
        if att.get("content_disposition") == "inline":
            continue
        name = att.get("filename") or "unnamed file"
        kind = file_kind(att)
        if kind is None:
            skipped.append(SkippedFile(name, UNSUPPORTED))
        elif (att.get("size") or 0) > MAX_BYTES[kind]:
            skipped.append(SkippedFile(name, TOO_LARGE[kind]))
        elif len(to_read) >= MAX_FILES_PER_EMAIL:
            skipped.append(SkippedFile(name, f"only {MAX_FILES_PER_EMAIL} files are read per email"))
        else:
            to_read.append((att, kind))
    return to_read, skipped


def decode_text(data: bytes) -> str:
    """Decode a text file. Raises ValueError for binary data posing as text."""
    if b"\x00" in data:
        raise ValueError("it is not a readable text file")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Older Windows tools save text as cp1252 rather than UTF-8.
        try:
            return data.decode("cp1252")
        except UnicodeDecodeError as exc:
            raise ValueError("it is not a readable text file") from exc


def download_document(inbox_id: str, message_id: str, attachment: dict, kind: str) -> Document:
    """Fetch the file from AgentMail. Raises ValueError if it isn't usable."""
    info = get_agentmail().inboxes.messages.get_attachment(
        inbox_id, message_id, attachment["attachment_id"]
    )
    response = httpx.get(info.download_url, timeout=30, follow_redirects=True)
    response.raise_for_status()
    data = response.content
    filename = info.filename or attachment.get("filename") or f"document.{kind}"
    # Check the real size and content too: the metadata comes from the sender's mail client.
    if len(data) > MAX_BYTES[kind]:
        raise ValueError(TOO_LARGE[kind])
    if kind == "pdf":
        if not data.startswith(b"%PDF-"):
            raise ValueError("it is not a valid PDF file")
        return Document(filename, "pdf", data)
    # Store text as UTF-8 so the agent never has to guess the encoding.
    return Document(filename, "text", decode_text(data).encode("utf-8"))


MAX_EXTRACTED_CHARS = 40_000  # ~10K tokens of document text per tool call


def document_text(doc: Document) -> str:
    """The document as text, for files the agent loads through a tool.

    Tool results are text, so a PDF is converted here (tables become Markdown tables)
    instead of being sent as a file. Scanned PDFs have no text layer and come back empty.
    """
    if doc.kind == "text":
        text = doc.data.decode("utf-8")
    else:
        with pymupdf.open(stream=doc.data, filetype="pdf") as pdf:
            text = pymupdf4llm.to_markdown(pdf, use_ocr=False, show_progress=False)
    text = text.strip()
    if len(text) > MAX_EXTRACTED_CHARS:
        text = text[:MAX_EXTRACTED_CHARS] + "\n[...document shortened]"
    return text


def load_documents(
    inbox_id: str, message_id: str, attachments: list[dict]
) -> tuple[list[Document], list[SkippedFile]]:
    """Apply the rules and download what passes. Blocking: call it from a thread."""
    to_read, skipped = split_attachments(attachments)
    documents: list[Document] = []
    for att, kind in to_read:
        name = att.get("filename") or f"document.{kind}"
        try:
            documents.append(download_document(inbox_id, message_id, att, kind))
        except ValueError as exc:
            skipped.append(SkippedFile(name, str(exc)))
        except httpx.HTTPError:
            logger.exception("Could not download attachment %s", name)
            skipped.append(SkippedFile(name, "it could not be downloaded"))
    return documents, skipped
