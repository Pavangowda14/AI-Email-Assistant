"""Checks that run before the LLM: emails the agent must never answer.

Cheap, deterministic, and they stop reply loops between automated senders.
"""

from email.utils import parseaddr

# Local parts (the bit before @) used by machines rather than people.
AUTOMATED_LOCAL_PARTS = {
    "noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "do_not_reply",
    "mailer-daemon", "postmaster", "bounce", "bounces", "notifications", "notification",
}
# Precedence values set by mailing lists, bulk senders and auto-responders.
AUTOMATED_PRECEDENCE = {"bulk", "junk", "list", "auto_reply"}
# Headers whose presence marks an auto-reply or a mailing-list message.
AUTOMATED_HEADERS = {"x-autoreply", "x-autorespond", "list-id", "list-unsubscribe"}


def skip_reason(
    message: dict, inbox_id: str, allowed_senders: list[str]
) -> str | None:
    """Return why this email must not be answered, or None if the agent may reply."""
    sender = parseaddr(message.get("from", ""))[1].lower()
    if not sender or "@" not in sender:
        return "no sender address"
    if sender == inbox_id.lower():
        return "own message"

    local_part, domain = sender.split("@", 1)
    if local_part in AUTOMATED_LOCAL_PARTS or local_part.startswith(("noreply", "no-reply")):
        return "automated sender address"

    headers = {k.lower(): str(v).strip().lower() for k, v in (message.get("headers") or {}).items()}
    # RFC 3834: anything other than "no" means the message was sent automatically.
    if headers.get("auto-submitted", "no") != "no":
        return "auto-submitted message"
    if headers.get("precedence") in AUTOMATED_PRECEDENCE:
        return "bulk or auto-reply message"
    if headers.keys() & AUTOMATED_HEADERS:
        return "auto-reply or mailing-list message"

    if allowed_senders and sender not in allowed_senders and domain not in allowed_senders:
        return "sender not on allowlist"
    return None
