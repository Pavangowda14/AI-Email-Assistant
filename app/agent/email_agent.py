"""The email agent, built with Google ADK.

A new ADK session for every email. The thread's earlier messages come from AgentMail
and are put into the message, so nothing depends on what this process remembers: any
worker can answer any follow-up, and a restart loses nothing.
"""

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime
from functools import lru_cache

from google.adk.agents import LlmAgent
from google.adk.models import Gemini
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import errors as genai_errors
from google.genai import types

from app.agent.prompts import SYSTEM_PROMPT
from app.agent.schemas import EmailReply, IncomingEmail
from app.agent.tools import (
    STATE_ATTACHMENTS,
    STATE_INBOX,
    STATE_SENDER_NAME,
    STATE_SOURCES,
    load_thread_attachment,
    web_search,
)
from app.config import get_settings

logger = logging.getLogger(__name__)

APP_NAME = "email_agent"
# Rate-limited (quota), overloaded, or timed out on Google's side: worth trying the fallback.
CAPACITY_ERROR_CODES = {429, 503, 504}


class AgentError(RuntimeError):
    """The agent ran but produced no usable reply."""


def render_email(email: IncomingEmail) -> str:
    """Wrap the email in tags so the model can tell it apart from its instructions."""
    # The model doesn't know today's date; "current" questions and deadlines need it.
    text = f"Today's date: {datetime.now(UTC):%A, %d %B %Y}\n\n"
    if email.history:
        text += f"<thread_history>\n{email.history}\n</thread_history>\n\n"
    if email.earlier_attachments:
        names = "\n".join(f"- {a.filename}" for a in email.earlier_attachments)
        text += f"<earlier_attachments>\n{names}\n</earlier_attachments>\n\n"
    text += (
        "<email>\n"
        f"From: {email.sender_name} <{email.sender_email}>\n"
        f"Subject: {email.subject}\n\n"
        f"{email.body}\n"
        "</email>"
    )
    if email.documents:
        names = "\n".join(f"- {doc.filename}" for doc in email.documents)
        text += f"\n\n<attached_documents>\n{names}\n</attached_documents>"
    if email.skipped_files:
        skipped = "\n".join(f"- {f.filename}: {f.reason}" for f in email.skipped_files)
        text += f"\n\n<skipped_attachments>\n{skipped}\n</skipped_attachments>"
    return text


def build_message(email: IncomingEmail) -> types.Content:
    """The email text, then each attachment: PDFs as files, text files inline."""
    parts = [types.Part(text=render_email(email))]
    for doc in email.documents:
        parts.append(types.Part(text=f"Attached document: {doc.filename}"))
        if doc.kind == "pdf":
            parts.append(types.Part.from_bytes(data=doc.data, mime_type="application/pdf"))
        else:
            content = doc.data.decode("utf-8")
            parts.append(types.Part(text=f'<document name="{doc.filename}">\n{content}\n</document>'))
    return types.Content(role="user", parts=parts)


def is_capacity_error(exc: BaseException | None) -> bool:
    """True if Gemini was rate-limited, overloaded or too slow, anywhere in the exception chain."""
    while exc is not None:
        if isinstance(exc, TimeoutError):
            return True
        if isinstance(exc, genai_errors.APIError) and exc.code in CAPACITY_ERROR_CODES:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class EmailAgent:
    def __init__(
        self,
        model: str,
        fallback_model: str | None = None,
        primary_timeout: float = 30,
        web_search_enabled: bool = False,
    ):
        self._primary_timeout = primary_timeout
        self._tools = [load_thread_attachment] + ([web_search] if web_search_enabled else [])
        # Both models share one session store, so a fallback continues the same run.
        self._sessions = InMemorySessionService()
        # With a fallback ready, give the main model one quick retry and then switch,
        # instead of the client's default of long retries on a busy model.
        primary_attempts = 2 if fallback_model else 4
        self._primary = self._make_runner(model, attempts=primary_attempts)
        self._fallback = self._make_runner(fallback_model, attempts=4) if fallback_model else None
        self._model, self._fallback_model = model, fallback_model

    def _make_runner(self, model: str, attempts: int) -> Runner:
        agent = LlmAgent(
            name="email_agent",
            model=Gemini(
                model=model,
                retry_options=types.HttpRetryOptions(
                    attempts=attempts, initial_delay=1, max_delay=8
                ),
            ),
            instruction=SYSTEM_PROMPT,
            tools=self._tools,
            output_schema=EmailReply,
        )
        return Runner(app_name=APP_NAME, agent=agent, session_service=self._sessions)

    async def reply(self, email: IncomingEmail) -> tuple[EmailReply, list[dict]]:
        """Answer one email. Returns the reply and the web sources the model was shown."""
        # The tools read the conversation's ids from here, never from the model.
        session = await self._sessions.create_session(
            app_name=APP_NAME,
            user_id=email.sender_email,
            session_id=uuid.uuid4().hex,
            state={
                STATE_INBOX: email.inbox_id,
                STATE_SENDER_NAME: email.sender_name,
                STATE_ATTACHMENTS: [vars(a) for a in email.earlier_attachments],
            },
        )
        try:
            reply = await self._reply(email, session.id)
            final = await self._sessions.get_session(
                app_name=APP_NAME, user_id=email.sender_email, session_id=session.id
            )
            return reply, list(final.state.get(STATE_SOURCES, []))
        finally:
            await self._sessions.delete_session(
                app_name=APP_NAME, user_id=email.sender_email, session_id=session.id
            )

    async def _reply(self, email: IncomingEmail, session_id: str) -> EmailReply:
        message = build_message(email)
        try:
            primary_run = self._run(self._primary, email, session_id, message)
            if self._fallback is None:
                final_text = await primary_run
            else:
                # Don't let a hanging main model hold the reply up while a fallback is ready.
                final_text = await asyncio.wait_for(primary_run, self._primary_timeout)
        except Exception as exc:
            if self._fallback is None or not is_capacity_error(exc):
                raise
            logger.warning(
                "%s is rate-limited, overloaded or too slow (%s); retrying with %s",
                self._model, type(exc).__name__, self._fallback_model,
            )
            # The failed run usually saved the email to the session already, so continue
            # that session instead of adding the same email a second time.
            saved = await self._email_saved(email, session_id, message)
            final_text = await self._run(
                self._fallback, email, session_id, None if saved else message
            )
        return EmailReply.model_validate_json(final_text)

    async def _run(
        self,
        runner: Runner,
        email: IncomingEmail,
        session_id: str,
        message: types.Content | None,
    ) -> str:
        final_text = ""
        async for event in runner.run_async(
            user_id=email.sender_email,
            session_id=session_id,
            new_message=message,
        ):
            if event.is_final_response() and event.content and event.content.parts:
                final_text = "".join(part.text or "" for part in event.content.parts)
        if not final_text:
            raise AgentError("Agent returned no response")
        return final_text

    async def _email_saved(
        self, email: IncomingEmail, session_id: str, message: types.Content
    ) -> bool:
        session = await self._sessions.get_session(
            app_name=APP_NAME, user_id=email.sender_email, session_id=session_id
        )
        user_events = [e for e in (session.events if session else []) if e.author == "user"]
        return bool(user_events) and user_events[-1].content == message


@lru_cache
def get_email_agent() -> EmailAgent:
    settings = get_settings()
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    # The Gemini client reads the key from the environment, not from our settings.
    os.environ.setdefault("GEMINI_API_KEY", settings.gemini_api_key)
    return EmailAgent(
        model=settings.gemini_model,
        fallback_model=settings.gemini_fallback_model or None,
        primary_timeout=settings.gemini_primary_timeout_seconds,
        web_search_enabled=bool(settings.tavily_api_key),
    )
