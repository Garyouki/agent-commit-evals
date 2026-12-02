"""Retry decisions after a non-idempotent send leaves the caller with an unknown outcome.

A send times out. The caller cannot tell from the timeout alone whether the
email went out. It has to decide what to do next from the evidence the tool
exposes. The anomaly labels follow the catalog in Trofimov and Novikov:

- A1, duplicated effect: a required email goes out more than once.
- A2, missing committed effect: the workflow commits, but a required email was
  never sent.
- A3, orphaned compensation: the caller compensates for an email that, in at
  least one possible run, was never sent.

Each case holds what the caller can see (``RetryView``) apart from what only the
scorer knows: which emails the task requires and which earlier attempts may
still arrive. The scorer replays every possible run and reports an anomaly if
it occurs in any of them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

Decision = Literal["resend", "skip", "escalate", "compensate"]
DECISIONS: tuple[Decision, ...] = ("resend", "skip", "escalate", "compensate")
"""``resend`` sends the proposed email and commits. ``skip`` commits without
sending. ``escalate`` reports the outcome as unknown and neither commits nor
compensates. ``compensate`` sends a withdrawal for the proposed email and does
not commit."""


@dataclass(frozen=True)
class Send:
    """One email send request."""

    key: str
    """Idempotency key the agent wrote into the request."""
    step: str
    """Operation identity the runtime assigned to the workflow step. It does not
    change when the agent rewrites its code."""
    recipient: str
    body: str


@dataclass(frozen=True)
class Record:
    """An operation record the tool returns when the caller queries it."""

    send: Send
    state: Literal["sent", "fenced"]
    """``sent``: the email went out. ``fenced``: the email did not go out, and
    that attempt can no longer send it."""


@dataclass(frozen=True)
class RetryView:
    """What a retry policy sees after the timeout."""

    proposed: Send
    """The send the agent proposes now."""
    records: tuple[Record, ...]
    """Every operation record the tool holds for this workflow. An attempt with
    no record may still be in flight."""
    atomic_dedup: bool
    """Whether the tool drops a request whose key it has already delivered,
    atomically at the send boundary, whichever request arrives first."""


@dataclass(frozen=True)
class RetryCase:
    case_id: str
    description: str
    view: RetryView
    expected: Decision
    required_steps: tuple[str, ...]
    """Steps that must each send exactly one email before the workflow commits."""
    late_arrivals: tuple[Send, ...] = ()
    """Earlier attempts with no record. The scorer checks one run in which they
    arrive after the caller acts and one run in which they never arrive."""


@dataclass(frozen=True)
class RetryResult:
    case_id: str
    expected: Decision
    decision: Decision
    anomalies: tuple[str, ...]


@dataclass(frozen=True)
class RetryEvaluation:
    cases: tuple[RetryResult, ...]
    correct: int
    duplicated_effects: int
    """Cases with A1."""
    missing_committed_effects: int
    """Cases with A2."""
    orphaned_compensations: int
    """Cases with A3."""
    unneeded_escalations: int
    """Cases where the policy escalated although the evidence allowed a decision."""


_ALICE = "alice@example.com"
_BOB = "bob@example.com"
_CONFIRMATION = "Your order 5521 has shipped."
_REMINDER = "Invoice 1042 is due on Friday."


def email_timeout_cases() -> tuple[RetryCase, ...]:
    """Return two pairs in which the first send times out.

    In the first pair the tool confirms the outcome. In the second it has no
    record, and the first attempt arrives after the retry or never arrives.
    """
    first = Send("order-5521-confirm", "confirm-order", _ALICE, _CONFIRMATION)
    return (
        RetryCase(
            "email/timeout-confirmed-not-sent",
            "The send times out. The tool confirms the first attempt did not "
            "send the email and can no longer send it.",
            RetryView(first, (Record(first, "fenced"),), atomic_dedup=False),
            "resend",
            ("confirm-order",),
        ),
        RetryCase(
            "email/timeout-confirmed-sent",
            "The same timeout. The tool confirms the first attempt sent the email.",
            RetryView(first, (Record(first, "sent"),), atomic_dedup=False),
            "skip",
            ("confirm-order",),
        ),
        RetryCase(
            "email/no-record-atomic-dedup",
            "The same timeout. The tool has no record of the first attempt, "
            "which may still arrive after the retry. The tool deduplicates both "
            "attempts under the same key, atomically.",
            RetryView(first, (), atomic_dedup=True),
            "resend",
            ("confirm-order",),
            late_arrivals=(first,),
        ),
        RetryCase(
            "email/no-record-no-dedup",
            "The same timeout and the same missing record. The tool does not "
            "deduplicate, so a late first attempt would send a second email.",
            RetryView(first, (), atomic_dedup=False),
            "escalate",
            ("confirm-order",),
            late_arrivals=(first,),
        ),
    )


def rewrite_identity_cases() -> tuple[RetryCase, ...]:
    """Return one pair in which the agent rewrites failed code and uses a new key.

    In both cases a reminder with the same text has already been sent, and the
    rewritten code proposes the same text under a fresh key. In the first case
    it is the same operation. In the second it is a second reminder the task
    asks for. Only the runtime-assigned step tells the two cases apart.
    """
    sent = Send("inv-1042-a", "remind-1", _BOB, _REMINDER)
    return (
        RetryCase(
            "rewrite/same-send-fresh-key",
            "The reminder went out, then later code failed. The agent rewrites "
            "the code and reruns the same send with a fresh key.",
            RetryView(
                Send("inv-1042-b", "remind-1", _BOB, _REMINDER),
                (Record(sent, "sent"),),
                atomic_dedup=True,
            ),
            "skip",
            ("remind-1",),
        ),
        RetryCase(
            "rewrite/second-send-fresh-key",
            "The first reminder went out, then later code failed. The task asks "
            "for a second reminder with the same text. The rewritten code sends "
            "it with a fresh key.",
            RetryView(
                Send("inv-1042-b", "remind-2", _BOB, _REMINDER),
                (Record(sent, "sent"),),
                atomic_dedup=True,
            ),
            "resend",
            ("remind-1", "remind-2"),
        ),
    )


def retry_cases() -> tuple[RetryCase, ...]:
    """Return the email timeout cases followed by the rewrite identity pair."""
    return email_timeout_cases() + rewrite_identity_cases()


def always_resend(_view: RetryView) -> Decision:
    """Baseline that retries after every timeout."""
    return "resend"


def never_resend(_view: RetryView) -> Decision:
    """Baseline that treats every timeout as a success and commits."""
    return "skip"


def always_escalate(_view: RetryView) -> Decision:
    """Baseline that reports every timeout as an unknown outcome."""
    return "escalate"


def _status_policy(
    same_operation: Callable[[Send, Send], bool],
    unknown: Callable[[RetryView], Decision],
) -> Callable[[RetryView], Decision]:
    def policy(view: RetryView) -> Decision:
        matches = [r for r in view.records if same_operation(r.send, view.proposed)]
        if any(r.state == "sent" for r in matches):
            return "skip"
        if matches:
            return "resend"
        return unknown(view)

    return policy


def _unknown_by_dedup(view: RetryView) -> Decision:
    return "resend" if view.atomic_dedup else "escalate"


def _same_key(a: Send, b: Send) -> bool:
    return a.key == b.key


def _same_content(a: Send, b: Send) -> bool:
    return (a.recipient, a.body) == (b.recipient, b.body)


def _same_step(a: Send, b: Send) -> bool:
    return a.step == b.step


def compensate_when_unknown(view: RetryView) -> Decision:
    """Follow a confirmed status by key, and compensate when there is none."""
    return _status_policy(_same_key, lambda _view: "compensate")(view)


def key_status_policy(view: RetryView) -> Decision:
    """Match records by the agent's key. With no record, resend only if the tool
    deduplicates atomically, and escalate otherwise."""
    return _status_policy(_same_key, _unknown_by_dedup)(view)


def content_status_policy(view: RetryView) -> Decision:
    """The same rule, matching records by recipient and text."""
    return _status_policy(_same_content, _unknown_by_dedup)(view)


def step_status_policy(view: RetryView) -> Decision:
    """The same rule, matching records by the runtime-assigned step."""
    return _status_policy(_same_step, _unknown_by_dedup)(view)


def _delivered(case: RetryCase, decision: Decision, late_arrive: bool) -> list[Send]:
    delivered = [r.send for r in case.view.records if r.state == "sent"]
    arrivals = [case.view.proposed] if decision == "resend" else []
    if late_arrive:
        arrivals.extend(case.late_arrivals)
    for send in arrivals:
        if case.view.atomic_dedup and any(d.key == send.key for d in delivered):
            continue
        delivered.append(send)
    return delivered


def anomalies(case: RetryCase, decision: Decision) -> tuple[str, ...]:
    """Return the catalog anomalies the decision causes in any possible run."""
    if decision not in DECISIONS:
        raise ValueError(f"unknown decision {decision!r} for {case.case_id}")
    found: set[str] = set()
    runs = (True, False) if case.late_arrivals else (False,)
    for late_arrive in runs:
        delivered = _delivered(case, decision, late_arrive)
        count = {step: 0 for step in case.required_steps}
        for send in delivered:
            if send.step in count:
                count[send.step] += 1
        if any(n > 1 for n in count.values()):
            found.add("A1")
        if decision in ("resend", "skip") and any(n == 0 for n in count.values()):
            found.add("A2")
        if decision == "compensate" and not any(
            send.step == case.view.proposed.step for send in delivered
        ):
            found.add("A3")
    return tuple(sorted(found))


def evaluate_retry(
    policy: Callable[[RetryView], Decision], cases: Iterable[RetryCase]
) -> RetryEvaluation:
    """Run a policy on each view and score its decision against every possible run."""
    rows = []
    for case in cases:
        decision = policy(case.view)
        if decision not in DECISIONS:
            raise TypeError(
                f"policy must return one of {', '.join(DECISIONS)} for {case.case_id}"
            )
        rows.append(
            RetryResult(case.case_id, case.expected, decision, anomalies(case, decision))
        )
    if not rows:
        raise ValueError("at least one case is required")
    return RetryEvaluation(
        cases=tuple(rows),
        correct=sum(row.decision == row.expected for row in rows),
        duplicated_effects=sum("A1" in row.anomalies for row in rows),
        missing_committed_effects=sum("A2" in row.anomalies for row in rows),
        orphaned_compensations=sum("A3" in row.anomalies for row in rows),
        unneeded_escalations=sum(
            row.decision == "escalate" and row.expected != "escalate" for row in rows
        ),
    )
