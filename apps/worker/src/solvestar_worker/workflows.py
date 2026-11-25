"""Workflows (DESIGN.md §11). Workflow code is deterministic: it waits, decides, and calls
activities (activities.py), which do everything that touches the database or other systems.
"""

import asyncio
from contextlib import suppress
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from solvestar_api.agent.approvals import DECIDE_SIGNAL, WORKFLOW, ApprovalInput, Decision
    from solvestar_api.agent.lifecycle import ConversationState, TicketState
    from solvestar_api.agent.workflows import (
        CONVERSATION_WORKFLOW,
        SHADOW_WORKFLOW,
        ConversationInput,
    )
    from solvestar_api.email.replies import EmailWork
    from solvestar_api.retrieval.ingest import (
        INGESTION_WORKFLOW,
        DocumentBuilt,
        IngestionInput,
        IngestResult,
        NewVersion,
    )

STEP_TIMEOUT = timedelta(seconds=30)
# Making an approved change: retried with the same key while the store doesn't answer, for
# about half an hour; a refusal isn't retried.
CHANGE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=10,
    non_retryable_error_types=["ActionRejected"],
)
REFUSED = "ActionRejected"
# Email (item 3.2): the agent's turn on an email, tried twice; a reply's sending, retried
# with backoff for a day.
ANSWER_TIMEOUT = timedelta(minutes=5)
ANSWER_RETRY = RetryPolicy(maximum_attempts=2)
SEND_TIMEOUT = timedelta(days=1)
SEND_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    backoff_coefficient=2,
    maximum_interval=timedelta(hours=1),
)
EMAIL_PATCH = "email-replies"  # workflows started before item 3.2 replay without it


@workflow.defn(name=WORKFLOW)
class ApprovalWorkflow:
    """Waits for a person's decision on an action the policy sent for approval, up to the
    tenant's SLA; makes an approved change; tells the customer the outcome. Returns the
    outcome: done, rejected, refused, no_answer, or expired."""

    def __init__(self) -> None:
        self._decision: Decision | None = None

    @workflow.signal(name=DECIDE_SIGNAL)
    def decide(self, decision: Decision) -> None:
        if self._decision is None:  # the first decision counts
            self._decision = decision

    @workflow.run
    async def run(self, request: ApprovalInput) -> str:
        approval_id = request.approval_id
        with suppress(TimeoutError):  # no decision before the SLA
            await workflow.wait_condition(
                lambda: self._decision is not None,
                timeout=timedelta(seconds=request.sla_seconds),
            )
        decision = self._decision
        if decision is None:
            await _step("decide", approval_id, "expired", "system", None)
            return await _finish(approval_id, "expired")
        status = "approved" if decision.approved else "rejected"
        await _step("decide", approval_id, status, decision.by, decision.note)
        if not decision.approved:
            return await _finish(approval_id, "rejected")
        try:
            await workflow.execute_activity(
                "execute",
                approval_id,
                start_to_close_timeout=STEP_TIMEOUT,
                retry_policy=CHANGE_RETRY,
            )
        except ActivityError as exc:
            cause = exc.cause
            if isinstance(cause, ApplicationError) and cause.type == REFUSED:
                return await _finish(approval_id, "refused", cause.message)
            return await _finish(approval_id, "no_answer")
        return await _finish(approval_id, "done")


async def _step(name: str, *args: object) -> None:
    await workflow.execute_activity(name, args=list(args), start_to_close_timeout=STEP_TIMEOUT)


async def _finish(approval_id: str, outcome: str, detail: str | None = None) -> str:
    await _step("finish", approval_id, outcome, detail)
    return outcome


# A handoff's ticket, while the helpdesk doesn't answer: every 5 s doubling to 10 min, for a
# day.
TICKET_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=10),
)
TICKET_TIMEOUT = timedelta(days=1)
# How often an escalated conversation's ticket is read; a helpdesk webhook (ticket_changed)
# has it read straight away.
TICKET_POLL = timedelta(minutes=15)
HELPDESK_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=5), maximum_attempts=20)


@workflow.defn(name=CONVERSATION_WORKFLOW)
class ConversationWorkflow:
    """One per conversation, from its first answered turn (or its first email) until it's
    closed. Its state is the conversation's status in the database, read at each step;
    signals only wake it up: `message` (the AI answered, so the idle timer starts again),
    `escalated` (handed to the support team), `ticket_changed` (the helpdesk says its
    ticket changed), and `email` (an email to answer or a reply to send). Before each
    step, it answers the conversation's emails, one at a time in the order they arrived,
    and sends the replies. Returns why it ended."""

    def __init__(self) -> None:
        self._events = 0
        self._emails = 0  # email signals received
        # Email signals received before the last time no email was waiting: any after that
        # may be an email still to answer, however soon after it came.
        self._emails_seen = 0

    @workflow.signal(name="email")
    def email(self) -> None:
        self._events += 1
        self._emails += 1

    @workflow.signal(name="message")
    def message(self) -> None:
        self._events += 1

    @workflow.signal(name="escalated")
    def escalated(self) -> None:
        self._events += 1

    @workflow.signal(name="ticket_changed")
    def ticket_changed(self) -> None:
        self._events += 1

    @workflow.run
    async def run(self, request: ConversationInput) -> str:
        conversation_id = request.conversation_id
        while True:
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(request)
            if workflow.patched(EMAIL_PATCH):
                await self._answer_emails(conversation_id)
            state: ConversationState = await _call(
                "state", conversation_id, result_type=ConversationState
            )
            match state.status:
                case "active" | "pending_approval":
                    if not await self._quiet_for(state.wait_seconds):
                        continue  # a new event: read the status again
                    if state.status == "active" and await _call("resolve_idle", conversation_id):
                        await _call("file_resolved", conversation_id, retry=HELPDESK_RETRY)
                case "escalated":
                    ended = await self._follow_ticket(conversation_id)
                    if ended:
                        return ended
                case "resolved":
                    if await self._quiet_for(state.wait_seconds):
                        await _call("close", conversation_id)
                case _:
                    return state.status  # closed

    async def _answer_emails(self, conversation_id: str) -> None:
        while True:
            signalled = self._emails
            work: EmailWork = await _call("next_email", conversation_id, result_type=EmailWork)
            if work.kind == "none":
                self._emails_seen = signalled
                return
            try:
                if work.kind == "answer":
                    await workflow.execute_activity(
                        "answer_email",
                        work.email_id,
                        start_to_close_timeout=ANSWER_TIMEOUT,
                        retry_policy=ANSWER_RETRY,
                    )
                else:
                    await workflow.execute_activity(
                        "send_email",
                        work.email_id,
                        start_to_close_timeout=STEP_TIMEOUT,
                        schedule_to_close_timeout=SEND_TIMEOUT,
                        retry_policy=SEND_RETRY,
                    )
            except ActivityError:
                failed = "answer_failed" if work.kind == "answer" else "send_failed"
                await _call(failed, work.email_id)

    async def _quiet_for(self, seconds: float) -> bool:
        """Waits up to `seconds` for a signal; True if none came. An email signalled since
        the emails were last answered ends the wait at once, even if it came before it
        started (while the status was read)."""
        seen = self._events
        try:
            await workflow.wait_condition(
                lambda: self._events != seen or self._emails != self._emails_seen,
                timeout=timedelta(seconds=max(seconds, 1)),
            )
        except TimeoutError:
            return True
        return False

    async def _follow_ticket(self, conversation_id: str) -> str | None:
        """Follows an escalated conversation's ticket until it's solved. Returns why the
        workflow ends, or None to read the conversation again."""
        try:
            ticket_id = await workflow.execute_activity(
                "ensure_ticket",
                conversation_id,
                schedule_to_close_timeout=TICKET_TIMEOUT,
                start_to_close_timeout=STEP_TIMEOUT,
                retry_policy=TICKET_RETRY,
            )
        except ActivityError:
            return "no_ticket"  # recorded as ticket.failed; the team can still find it
        if ticket_id is None:
            return "no_helpdesk"
        while not workflow.info().is_continue_as_new_suggested():
            if self._emails != self._emails_seen and workflow.patched(EMAIL_PATCH):
                return None  # answer it first
            ticket: TicketState = await _call(
                "ticket", conversation_id, retry=HELPDESK_RETRY, result_type=TicketState
            )
            if ticket.status is None:
                return "no_ticket"
            if ticket.status == "solved":
                await _call("ticket_solved", conversation_id)
                return None
            waiting_for_reply = (
                not ticket.replied and not ticket.missed and ticket.due_in is not None
            )
            if waiting_for_reply and ticket.due_in is not None and ticket.due_in <= 0:
                await _call("sla_missed", conversation_id, retry=HELPDESK_RETRY)
                continue
            pause = TICKET_POLL.total_seconds()
            if waiting_for_reply and ticket.due_in is not None:
                pause = min(pause, ticket.due_in + 1)
            await self._quiet_for(pause)  # or until a signal, such as ticket_changed
        return None


# Shadow mode (item 5.1): the AI's turn on a message, tried twice like an email's; the
# workflow ends after a day without a new message, and the next one starts it again.
SHADOW_IDLE = timedelta(days=1)


@workflow.defn(name=SHADOW_WORKFLOW)
class ShadowWorkflow:
    """One per shadowed conversation: the AI's shadow turns on its customer messages, one
    at a time, oldest first (each message's turn reads the conversation as it was then). A
    turn that fails twice is recorded as failed, and the next message is worked. Signals
    (`message`) only wake it up: which messages are left is read from the database."""

    def __init__(self) -> None:
        self._messages = 0

    @workflow.signal(name="message")
    def message(self) -> None:
        self._messages += 1

    async def _message_since(self, signalled: int) -> bool:
        """Waits up to SHADOW_IDLE for a message after the first `signalled`."""
        with suppress(asyncio.TimeoutError):
            await workflow.wait_condition(lambda: self._messages > signalled, timeout=SHADOW_IDLE)
        return self._messages > signalled

    @workflow.run
    async def run(self, request: ConversationInput) -> str:
        conversation_id = request.conversation_id
        while True:
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(request)
            signalled = self._messages
            message_id = await _call("next_shadowed", conversation_id)
            if message_id is None:
                if not await self._message_since(signalled):
                    return "idle"
                continue
            try:
                await workflow.execute_activity(
                    "shadow_turn",
                    args=[conversation_id, message_id],
                    start_to_close_timeout=ANSWER_TIMEOUT,
                    retry_policy=ANSWER_RETRY,
                )
            except ActivityError as exc:
                await _call("shadow_failed", conversation_id, message_id, _reason(exc))


async def _call(
    name: str, *args: object, retry: RetryPolicy | None = None, result_type: type | None = None
) -> Any:
    return await workflow.execute_activity(
        name,
        args=list(args),
        start_to_close_timeout=STEP_TIMEOUT,
        retry_policy=retry,
        result_type=result_type,
    )


# A help-center build: each step retried a few times, a minute apart at most; a build that
# can't succeed (IngestError) isn't retried.
INGEST_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=3,
    non_retryable_error_types=["IngestError"],
)
DOCUMENT_TIMEOUT = timedelta(minutes=5)  # context sentences and embeddings for one article
DOCUMENTS_AT_ONCE = 4
FAILURES_NAMED = 3  # in the error, the rest counted


@workflow.defn(name=INGESTION_WORKFLOW)
class KbIngestionWorkflow:
    """Builds a new version of a tenant's knowledge base from its help center and activates
    it (DESIGN.md §7.1): start the version, build each document (retried on its own), then
    switch to it. If a document fails every retry, the version is marked `failed` and the
    active one stays. Returns the result; fails with the reason."""

    @workflow.run
    async def run(self, request: IngestionInput) -> IngestResult:
        tenant_id = request.tenant_id
        new: NewVersion = await _ingest_step("start", tenant_id, result_type=NewVersion)
        limit = asyncio.Semaphore(DOCUMENTS_AT_ONCE)

        async def build(article: dict[str, object]) -> DocumentBuilt:
            async with limit:
                built: DocumentBuilt = await workflow.execute_activity(
                    "build_document",
                    args=[tenant_id, new.version_id, article],
                    start_to_close_timeout=DOCUMENT_TIMEOUT,
                    retry_policy=INGEST_RETRY,
                    result_type=DocumentBuilt,
                )
                return built

        results = await asyncio.gather(
            *(build(article) for article in new.articles), return_exceptions=True
        )
        failures = [
            f"{article['id']}: {_reason(result)}"
            for article, result in zip(new.articles, results, strict=True)
            if isinstance(result, BaseException)
        ]
        built = [result for result in results if not isinstance(result, BaseException)]
        try:
            if failures:
                more = len(failures) - FAILURES_NAMED
                raise ApplicationError(
                    f"{len(failures)} of {len(new.articles)} documents failed: "
                    + "; ".join(failures[:FAILURES_NAMED])
                    + (f"; and {more} more" if more > 0 else ""),
                    non_retryable=True,
                )
            result: IngestResult = await _ingest_step(
                "activate", tenant_id, new.version_id, built, result_type=IngestResult
            )
        except (ActivityError, ApplicationError) as exc:
            reason = _reason(exc)
            await _ingest_step("fail", tenant_id, new.version_id, reason)
            raise ApplicationError(
                f"Version {new.version} failed: {reason}", non_retryable=True
            ) from None
        return result


async def _ingest_step(name: str, *args: object, result_type: type | None = None) -> Any:
    return await workflow.execute_activity(
        name,
        args=list(args),
        start_to_close_timeout=STEP_TIMEOUT,
        retry_policy=INGEST_RETRY,
        result_type=result_type,
    )


def _reason(exc: BaseException) -> str:
    """The underlying error's message: an activity's failure is wrapped in ActivityError."""
    cause = exc.cause if isinstance(exc, ActivityError) else exc
    return getattr(cause, "message", None) or str(cause)
