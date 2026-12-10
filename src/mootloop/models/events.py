"""Journal events (a discriminated union on ``kind``) and the `RunState` that a pure
`fold` derives from them.

The journal is the single source of truth for a run; state is *always* derived by
replaying events, so a resume after a kill is exactly a re-fold (plan D10).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from mootloop.models.common import (
    MatterId,
    RubricId,
    RunId,
    StrictModel,
    TaskSpecId,
    TaskSpecLockId,
    TurnId,
    canonical_json_sha256,
)
from mootloop.models.gates import GateResult
from mootloop.models.journal_snapshot import SnapshotModel, SnapshotObject, snapshot_object_data
from mootloop.models.run import TurnRecord

# Run lifecycle statuses (plan D5/Phase 5). ``capped`` is a graceful budget
# checkpoint reopened by ``CapRaised``; ``needs_decisions`` is a finish blocked on an
# open hard-human attorney gate (reopened when it resolves); ``checkpoint`` is a
# gated-mode stage-boundary pause reopened by ``CheckpointCleared``; ``paused`` is an
# operator/worker pause reopened by ``RunResumed`` (plan FE-1); ``needs_attention`` is
# an operator-blocked halt (a counter-capped turn or a driver auth/turn failure)
# reopened by ``RunReopened`` (``mootloop run reopen``).
RunStatus = Literal[
    "running",
    "finished",
    "needs_attention",
    "capped",
    "needs_decisions",
    "checkpoint",
    "paused",
]

# Run execution mode (plan D12): autonomous batches gates, gated pauses at
# checkpoints, observed streams a STATUS.md view.
RunMode = Literal["autonomous", "gated", "observed"]


class QueueIntent(SnapshotModel):
    """Immutable logical work committed atomically with ``RunStarted``.

    The queue is a derived at-least-once delivery mechanism. Exact payload bytes and
    their digest ride in the journal so recovery never consults mutable live sources
    to decide what work the launch requested.
    """

    item_id: str
    lane: Literal["interactive", "run"]
    kind: str
    enqueued_at: str
    payload: SnapshotObject = Field(default_factory=dict, validate_default=True)
    payload_sha256: str

    @classmethod
    def create(
        cls,
        *,
        item_id: str,
        lane: Literal["interactive", "run"],
        kind: str,
        enqueued_at: str,
        payload: dict[str, Any] | None = None,
    ) -> QueueIntent:
        exact_payload = payload or {}
        return cls(
            item_id=item_id,
            lane=lane,
            kind=kind,
            enqueued_at=enqueued_at,
            payload=exact_payload,
            payload_sha256=canonical_json_sha256(exact_payload),
        )

    @model_validator(mode="after")
    def _digest_matches_payload(self) -> QueueIntent:
        if self.payload_sha256 != canonical_json_sha256(snapshot_object_data(self.payload)):
            raise ValueError("payload_sha256 does not match queue intent payload")
        return self


def validate_run_queue_intent(intent: QueueIntent, *, matter_id: str, run_id: str) -> QueueIntent:
    """Revalidate mutable nested payload data and bind launch work to its run."""
    validated = QueueIntent.model_validate(intent.model_dump(mode="python"))
    expected_item_id = f"run:{matter_id}:{run_id}"
    if (
        validated.item_id != expected_item_id
        or validated.lane != "run"
        or validated.kind != "run_turn"
        or validated.payload
    ):
        raise ValueError(
            "run queue intent must target its enclosing matter/run as empty run_turn work"
        )
    return validated


class RunStarted(SnapshotModel):
    kind: Literal["run_started"] = "run_started"
    run_id: RunId
    matter_id: MatterId
    task: str
    rubric_version: RubricId
    config_digest: str
    # Exact bytes of the immutable launch manifest. Optional only so historical
    # journals still parse; every lifecycle operation fails closed when it is absent.
    context_manifest_sha256: str | None = None
    mode: RunMode = "autonomous"
    # The on-ramp TaskSpec this run started from, when any (plan FE-2.5). Optional so
    # older journals and direct ``start_run(task=...)`` calls fold unchanged.
    task_spec_id: TaskSpecId | None = None
    # Exact human approval snapshotted by the launch manifest. Optional for historical
    # journals and direct task starts that do not use the on-ramp.
    task_spec_lock_id: TaskSpecLockId | None = None
    task_spec_lock_sha256: str | None = None
    # Optional for historical and explicitly local runs. Hosted starts commit this
    # intent in the same fsync as RunStarted, closing the journal-to-queue crash gap.
    queue_intent: QueueIntent | None = None

    @model_validator(mode="after")
    def _queue_intent_matches_run(self) -> RunStarted:
        if self.queue_intent is not None:
            validate_run_queue_intent(
                self.queue_intent,
                matter_id=self.matter_id,
                run_id=self.run_id,
            )
        return self


class RunEnqueued(SnapshotModel):
    """Durable acknowledgment that the launch intent reached the queue.

    This is informational and deliberately does not affect the folded run lifecycle.
    """

    kind: Literal["run_enqueued"] = "run_enqueued"
    item_id: str
    payload_sha256: str


class StageStarted(SnapshotModel):
    kind: Literal["stage_started"] = "stage_started"
    stage: str


class TurnCompleted(SnapshotModel):
    kind: Literal["turn_completed"] = "turn_completed"
    record: TurnRecord


class TurnDiscarded(SnapshotModel):
    kind: Literal["turn_discarded"] = "turn_discarded"
    turn_id: TurnId
    reason: str
    attempt: int
    # What exactly failed (compact validation errors / gate findings), replayed into
    # the retry prompt so the next attempt can self-correct instead of repeating the
    # mistake blind. Defaults empty so pre-existing journal events still parse.
    detail: str = ""


class GateEvaluated(SnapshotModel):
    kind: Literal["gate_evaluated"] = "gate_evaluated"
    turn_id: TurnId
    result: GateResult


class SpendRecorded(SnapshotModel):
    kind: Literal["spend_recorded"] = "spend_recorded"
    turn_id: TurnId
    input_tokens: int
    cache_read: int
    cache_write: int
    output_tokens: int
    model: str
    usd_equiv: float
    billing_mode: Literal["subscription", "api"] = "subscription"
    # Optional so journals written before provider-call identity was introduced still
    # parse and fold unchanged.
    provider_call_id: str | None = None


class RunFinished(SnapshotModel):
    kind: Literal["run_finished"] = "run_finished"
    status: RunStatus


class CapRaised(SnapshotModel):
    """The hard budget cap was raised (``mootloop run raise-cap``). Reopens a capped
    run to ``running`` and lifts the effective cap (plan D5, resumable checkpoint)."""

    kind: Literal["cap_raised"] = "cap_raised"
    to_usd: float


class DecisionRecorded(SnapshotModel):
    """An attorney-gate decision was resolved (plan P-28/D11). The authoritative copy
    lives in ``decisions/decisions.jsonl``; this is the journal's audit trail."""

    kind: Literal["decision_recorded"] = "decision_recorded"
    decision_id: str
    decision_kind: str
    action: str
    status: str
    decided_by: str
    source: str
    decided_at: str


class CheckpointReached(SnapshotModel):
    """A gated-mode run paused at a stage boundary (or on open policy-delegable
    decisions). Cleared by ``CheckpointCleared`` (``mootloop run continue``)."""

    kind: Literal["checkpoint_reached"] = "checkpoint_reached"
    boundary: str


class CheckpointCleared(SnapshotModel):
    """The operator cleared a gated-mode checkpoint; the run reopens to ``running``."""

    kind: Literal["checkpoint_cleared"] = "checkpoint_cleared"
    boundary: str


class RunPaused(SnapshotModel):
    """The run paused without finishing (plan FE-1). ``reason`` is generic free-form
    (e.g. ``"capacity"`` | ``"drain"`` | ``"manual"``). A paused run is non-terminal:
    it stops ticking but is not complete, and ``RunResumed`` reopens it to ``running``."""

    kind: Literal["run_paused"] = "run_paused"
    reason: str


class RunResumed(SnapshotModel):
    """The operator/worker resumed a paused run; it reopens to ``running`` (plan FE-1)."""

    kind: Literal["run_resumed"] = "run_resumed"


class RunReopened(SnapshotModel):
    """The operator reopened a ``needs_attention`` run (``mootloop run reopen``) after
    fixing what blocked it. Reopens the run to ``running``.

    ``grant_attempts`` raises the run's retry ceiling by that many attempts, which is
    what clears a *counter-capped* block: the turn that exhausted its attempts gets a
    fresh budget instead of re-blocking on its next discard. ``reason`` is the
    operator's (always required) justification. ``forced`` remains solely so journals
    written by the short-lived pre-release schema can still be replayed; new reopen
    calls never expose or set an override."""

    kind: Literal["run_reopened"] = "run_reopened"
    reason: str
    grant_attempts: int = Field(default=0, ge=0)
    forced: bool = False
    reopened_by: str = "operator"

    @field_validator("reason")
    @classmethod
    def _non_empty_reason(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("reason must be non-empty")
        return stripped


class TurnIntent(SnapshotModel):
    """A spend write-ahead ledger entry (plan FD-6): recorded *before* a turn calls the
    provider. It is folded as *pending* spend until a matching ``SpendRecorded``
    for the same ``turn_id`` reconciles it. The cap counts every
    unreconciled intent at ``max_plausible_usd`` (conservative), so an in-flight turn
    can never push a run past its budget cap unnoticed."""

    kind: Literal["turn_intent"] = "turn_intent"
    turn_id: TurnId
    model: str
    billing_mode: Literal["subscription", "api"]
    max_plausible_usd: float


JournalEvent = Annotated[
    RunStarted
    | RunEnqueued
    | StageStarted
    | TurnCompleted
    | TurnDiscarded
    | GateEvaluated
    | SpendRecorded
    | RunFinished
    | CapRaised
    | DecisionRecorded
    | CheckpointReached
    | CheckpointCleared
    | RunPaused
    | RunResumed
    | RunReopened
    | TurnIntent,
    Field(discriminator="kind"),
]


class RunState(StrictModel):
    """The derived view a `fold` produces — never persisted, always recomputed."""

    run_id: str | None = None
    matter_id: str | None = None
    task: str | None = None
    rubric_version: str | None = None
    context_manifest_sha256: str | None = None
    task_spec_id: str | None = None
    mode: RunMode = "autonomous"
    status: RunStatus = "running"
    pause_reason: str | None = None
    current_stage: str | None = None
    completed_turns: dict[str, TurnRecord] = Field(default_factory=dict)
    discarded: dict[str, int] = Field(default_factory=dict)
    # turn_id -> the most recent discard's detail (validation errors / gate findings);
    # injected into that turn's retry prompt (plan: retry feedback).
    discard_details: dict[str, str] = Field(default_factory=dict)
    cleared_checkpoints: set[str] = Field(default_factory=set)
    total_spend_usd: float = 0.0
    total_input_tokens: int = 0
    total_cache_read: int = 0
    total_cache_write: int = 0
    total_output_tokens: int = 0
    cap_raised_to: float | None = None
    # Extra retry attempts granted by ``RunReopened`` events, added to the driver's
    # ``max_attempts`` to form the run's effective per-turn retry ceiling.
    attempts_granted: int = 0
    # Write-ahead spend ledger (plan FD-6): turn_id -> max_plausible_usd for intents
    # that have NOT yet been reconciled by a matching SpendRecorded.
    pending_intents: dict[str, float] = Field(default_factory=dict)

    @property
    def finished(self) -> bool:
        """Not schedulable *right now* — any non-``running`` status. This includes the
        non-terminal pauses (``paused`` / ``checkpoint`` / ``needs_decisions``): the
        planner emits no work while they hold. Use ``is_terminal`` to ask whether the
        run has completed for good."""
        return self.status != "running"

    @property
    def is_terminal(self) -> bool:
        """The run is complete for good — a terminal state no *resume* reopens.
        ``paused`` / ``checkpoint`` / ``needs_decisions`` / ``running`` are all
        NON-terminal (they stop ticking but are not done); only ``finished`` /
        ``needs_attention`` / ``capped`` are terminal (plan FE-1).

        Terminal is not irreversible: ``capped`` reopens on an explicit ``CapRaised``
        and ``needs_attention`` on an explicit ``RunReopened``. Both are deliberate
        operator verbs, never something the driver loop does on its own."""
        return self.status in ("finished", "needs_attention", "capped")

    def is_completed(self, turn_id: str) -> bool:
        return turn_id in self.completed_turns
