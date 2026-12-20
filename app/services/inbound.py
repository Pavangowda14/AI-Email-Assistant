"""Turn an AgentMail message into the email the agent reads."""

from email.utils import parseaddr

from app.agent.schemas import Document, IncomingEmail, SkippedFile, ThreadAttachment


def to_incoming_email(
    message: dict,
    documents: list[Document],
    skipped_files: list[SkippedFile],
    history: str = "",
    earlier_attachments: list[ThreadAttachment] | None = None,
) -> IncomingEmail:
    sender_name, sender = parseaddr(message.get("from") or "")
    return IncomingEmail(
        sender_name=sender_name,
        sender_email=sender.lower(),
        subject=message.get("subject") or "(no subject)",
        # extracted_text is only the new part of the email, without the quoted history.
        body=message.get("extracted_text") or message.get("text") or message.get("preview") or "",
        inbox_id=message["inbox_id"],
        thread_id=message["thread_id"],
        documents=tuple(documents),
        skipped_files=tuple(skipped_files),
        history=history,
        earlier_attachments=tuple(earlier_attachments or ()),
    )
