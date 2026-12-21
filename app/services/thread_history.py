"""Earlier messages in the thread, fetched from AgentMail for each job.

AgentMail is the thread's memory, so any worker can answer any follow-up, and a restart
loses nothing. The text of earlier messages is always given to the agent; earlier
attachments are only listed by name, and the agent loads one with a tool when it needs it.
"""

from datetime import UTC, datetime
from email.utils import parseaddr

from app.agent.schemas import ThreadAttachment
from app.services.agentmail_client import get_agentmail
from app.services.attachments import file_kind

MAX_MESSAGES = 20  # fetched from AgentMail, newest first
HISTORY_BUDGET_CHARS = 8000  # all earlier messages together
MAX_MESSAGE_CHARS = 2000  # any one message


def _time(value: str | None) -> datetime:
    """Parse an AgentMail timestamp. Compare these, not the strings: precision varies."""
    if not value:
        return datetime.min.replace(tzinfo=UTC)
    return datetime.fromisoformat(value)


def _render(message: dict, own_address: str) -> str:
    _, sender = parseaddr(message.get("from") or "")
    who = "You (the assistant)" if sender.lower() == own_address else message.get("from")
    # extracted_text leaves out the quoted reply chain, which would repeat every message.
    body = (message.get("extracted_text") or message.get("text") or message.get("preview") or "")
    body = body.strip()
    if len(body) > MAX_MESSAGE_CHARS:
        body = body[:MAX_MESSAGE_CHARS] + " [...message shortened]"
    text = f"<message from=\"{who}\" date=\"{message.get('timestamp') or ''}\">\n{body}\n"
    names = [a.get("filename") for a in message.get("attachments") or []
             if a.get("content_disposition") != "inline" and a.get("filename")]
    if names:
        text += "Attachments: " + ", ".join(names) + "\n"
    return text + "</message>"


def load_thread_history(
    inbox_id: str, thread_id: str, current_message_id: str, current_timestamp: str
) -> tuple[str, list[ThreadAttachment]]:
    """Return (earlier messages as text, oldest first; attachments in earlier messages).

    Only messages sent before the current one: if the sender wrote again before this
    job ran, that newer email is answered by its own job and must not leak in here.
    Messages are added newest first until the budget runs out, so the most recent
    context always fits. Empty for the first email in a thread.
    """
    thread = get_agentmail().inboxes.threads.get(inbox_id, thread_id, limit=MAX_MESSAGES)
    messages = [m.model_dump(by_alias=True, mode="json") for m in thread.messages]
    cutoff = _time(current_timestamp)
    earlier = [
        m for m in messages
        if m["message_id"] != current_message_id and _time(m.get("timestamp")) < cutoff
    ]
    earlier.sort(key=lambda m: _time(m.get("timestamp")), reverse=True)

    rendered: list[str] = []
    used = 0
    for message in earlier:
        text = _render(message, inbox_id.lower())
        if rendered and used + len(text) > HISTORY_BUDGET_CHARS:
            break
        rendered.append(text)
        used += len(text)
    omitted = len(earlier) - len(rendered) + (1 if thread.next_page_token else 0)
    history = "\n\n".join(reversed(rendered))
    if history and omitted:
        history = f"[{omitted} or more older messages omitted]\n\n{history}"

    attachments: dict[str, ThreadAttachment] = {}
    for message in earlier:  # newest first, so a file sent twice keeps its latest copy
        for att in message.get("attachments") or []:
            name = att.get("filename")
            kind = file_kind(att)
            if not name or not kind or att.get("content_disposition") == "inline":
                continue
            attachments.setdefault(name, ThreadAttachment(
                filename=name,
                message_id=message["message_id"],
                attachment_id=att["attachment_id"],
                kind=kind,
                size=att.get("size") or 0,
            ))
    return history, list(attachments.values())
