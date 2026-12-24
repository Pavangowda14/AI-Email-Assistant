"""Data going into and out of the email agent."""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field


@dataclass(frozen=True)
class Document:
    """An attachment the agent will read: a PDF, or a plain-text file stored as UTF-8."""

    filename: str
    kind: Literal["pdf", "text"]
    data: bytes


@dataclass(frozen=True)
class SkippedFile:
    """An attachment we didn't give the agent, and why. The agent tells the sender."""

    filename: str
    reason: str


@dataclass(frozen=True)
class ThreadAttachment:
    """A file sent earlier in the thread. The agent can load it with a tool if needed."""

    filename: str
    message_id: str
    attachment_id: str
    kind: Literal["pdf", "text"]
    size: int


@dataclass(frozen=True)
class IncomingEmail:
    sender_name: str
    sender_email: str
    subject: str
    body: str
    inbox_id: str
    thread_id: str
    documents: tuple[Document, ...] = ()
    skipped_files: tuple[SkippedFile, ...] = ()
    # Earlier messages in the thread as text, oldest first. Empty for a new thread.
    history: str = ""
    earlier_attachments: tuple[ThreadAttachment, ...] = ()


class GeneratedFile(BaseModel):
    """A file the agent writes; our code builds it in the chosen format and attaches it."""

    format: Literal["pdf", "docx", "pptx", "xlsx", "csv", "html", "txt", "md"] = Field(
        description=(
            "pdf: a finished document to read or print. docx: a Word document the sender "
            "will edit. pptx: a slide deck ('## ' headings start slides). xlsx: a "
            "spreadsheet (each Markdown table becomes a sheet). csv: one table of data. "
            "html: a web page. txt / md: plain text or Markdown."
        )
    )
    filename: str = Field(description="Short descriptive file name, e.g. 'Q4-summary'.")
    title: str = Field(
        description="The document's title, shown at the top (the cover slide for pptx)."
    )
    content: str = Field(
        description=(
            "The full file content in Markdown: '## ' headings, '- ' bullets, numbered "
            "lists, **bold**, and pipe tables (for xlsx and csv, the data as pipe tables). "
            "No HTML, no images, no title heading."
        )
    )


class EmailReply(BaseModel):
    """What the model must return. Our code adds the signature."""

    status: Literal["answered", "needs_clarification", "cannot_answer"] = Field(
        description=(
            "answered: the reply fully addresses the request. "
            "needs_clarification: the reply asks the sender for missing details. "
            "cannot_answer: the request is outside what you can help with."
        )
    )
    reply_body: str = Field(
        description=(
            "The reply email: a greeting line, then the body. "
            "No sign-off, no signature, no subject line."
        )
    )
    attachments: list[GeneratedFile] = Field(
        default_factory=list,
        description=(
            "Files to attach to the reply (at most 3). Only when the sender asks for a "
            "file or document, or when the answer is clearly better as one (a long report, "
            "a table they will work with); otherwise an empty list."
        ),
    )
