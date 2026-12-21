"""The email agent, built with Google ADK.

A new ADK session for every run. The thread's earlier messages come from AgentMail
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
        step_timeout: float = 45,
        fallback_step_timeout: float = 90,
        web_search_enabled: bool = False,
    ):
        self._step_timeout = step_timeout
        self._fallback_step_timeout = fallback_step_timeout
        self._tools = [load_thread_attachment] + ([web_search] if web_search_enabled else [])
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
        message = build_message(email)
        try:
            return await self._attempt(self._primary, email, message, self._step_timeout)
        except Exception as exc:
            if self._fallback is None or not is_capacity_error(exc):
                raise
            logger.warning(
                "%s is rate-limited, overloaded or too slow (%s); retrying with %s",
                self._model, type(exc).__name__, self._fallback_model,
            )
        # A fresh session, not the failed one: a run cut off mid-way can leave a tool
        # call without its result, which the model would reject. Tools may run again.
        return await self._attempt(self._fallback, email, message, self._fallback_step_timeout)

    async def _attempt(
        self, runner: Runner, email: IncomingEmail, message: types.Content, step_timeout: float
    ) -> tuple[EmailReply, list[dict]]:
        """One run in its own session, deleted afterwards."""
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
            final_text = await self._run(runner, email, session.id, message, step_timeout)
            final = await self._sessions.get_session(
                app_name=APP_NAME, user_id=email.sender_email, session_id=session.id
            )
            return EmailReply.model_validate_json(final_text), list(
                final.state.get(STATE_SOURCES, [])
            )
        finally:
            await self._sessions.delete_session(
                app_name=APP_NAME, user_id=email.sender_email, session_id=session.id
            )

    async def _run(
        self,
        runner: Runner,
        email: IncomingEmail,
        session_id: str,
        message: types.Content,
        step_timeout: float,
    ) -> str:
        """Run the agent, allowing each step (one model reply or one tool call) step_timeout.

        A limit per step rather than for the whole run, so a run that searches and reads
        a file isn't mistaken for a hanging model.
        """
        final_text = ""
        events = runner.run_async(
            user_id=email.sender_email, session_id=session_id, new_message=message
        )
        try:
            while True:
                try:
                    event = await asyncio.wait_for(anext(events), step_timeout)
                except StopAsyncIteration:
                    break
                if event.is_final_response() and event.content and event.content.parts:
                    final_text = "".join(part.text or "" for part in event.content.parts)
        finally:
            await events.aclose()
        if not final_text:
            raise AgentError("Agent returned no response")
        return final_text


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
        step_timeout=settings.agent_step_timeout_seconds,
        fallback_step_timeout=settings.agent_fallback_step_timeout_seconds,
        web_search_enabled=bool(settings.tavily_api_key),
    )
