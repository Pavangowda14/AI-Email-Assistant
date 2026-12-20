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
