"""Run vocabulary: personas, the `TurnSpec` the orchestrator hands a driver, the
per-schema `TurnOutput` models a persona must return, and the `TurnRecord` a
completed turn folds into.

A turn *completes* only when its raw text parses as valid JSON for its declared
output schema (the derailment contract, plan D11). The schema registry
(`OUTPUT_SCHEMAS`) is the single place output-schema names bind to models.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator

from mootloop.models.common import RequestId, RunId, StrictModel, TurnId
from mootloop.models.gates import GateResult
from mootloop.models.journal_snapshot import SnapshotModel, SnapshotObject, SnapshotSequence


class PersonaName(StrEnum):
    """The personas that can own a turn (plan D12 canonical vocabulary)."""

    ASSOCIATE = "associate"
    PARTNER = "partner"
    OC_ASSOCIATE = "oc_associate"
    OC_PARTNER = "oc_partner"
    JUDGE = "judge"
    JUROR = "juror"
    RUBRIC_JUDGE = "rubric_judge"
    CITE_CHECKER = "cite_checker"

    @property
    def body_slug(self) -> str:
        """Filename stem under ``personas/`` (``oc_associate`` -> ``oc-associate``)."""
        return self.value.replace("_", "-")

    @property
    def role(self) -> str:
        """Budget model-mix role (plan D5): ``personas`` | ``judges`` | ``rubric`` |
        ``cite``. A run's tier maps each role to a concrete model at plan time."""
        return _PERSONA_ROLE[self]


# Persona -> budget model-mix role (plan D5 tiers vary model per role).
_PERSONA_ROLE: dict[PersonaName, str] = {
    PersonaName.ASSOCIATE: "personas",
    PersonaName.PARTNER: "personas",
    PersonaName.OC_ASSOCIATE: "personas",
    PersonaName.OC_PARTNER: "personas",
    PersonaName.JUDGE: "judges",
    PersonaName.JUROR: "judges",
    PersonaName.RUBRIC_JUDGE: "rubric",
    PersonaName.CITE_CHECKER: "cite",
}


# --- output schema names ----------------------------------------------------
SCHEMA_DRAFT = "draft"
SCHEMA_CRITIQUE = "critique"
SCHEMA_JUDGE = "judge"
SCHEMA_NARRATIVE = "narrative_assessment"
SCHEMA_JUROR = "juror"
SCHEMA_RUBRIC = "rubric_score"
SCHEMA_CITE_CHECK = "cite_check"


class TurnSpec(SnapshotModel):
    """Everything a driver needs to run one persona turn — and nothing more.

    ``prompt_context`` carries the injected inputs (request text, facts, prior
    outputs) as plain data; the rendered prompt is assembled from the launch-snapshotted
    persona body plus this context, never stored here.
    """

    turn_id: TurnId
    run_id: RunId
    persona: PersonaName
    request_id: RequestId | None = None
    stage: str
    prompt_context: SnapshotObject = Field(default_factory=dict, validate_default=True)
    output_schema_name: str
    attempt: int = 1
    model: str | None = None  # resolved from the run's budget tier at plan time (D5)


# --- persona output schemas -------------------------------------------------


class Objection(StrictModel):
    """A single objection raised in a draft response."""

    basis: str
    text: str


RfaDisposition = Literal["admit", "deny", "qualify", "lack_of_knowledge"]


class DraftOutput(StrictModel):
    """An Associate (or bolster) draft response to one request."""

    response_text: str
    objections: list[Objection] = Field(default_factory=list)
    candidate_citations: list[str] = Field(default_factory=list)
    fact_ids_used: list[str] = Field(default_factory=list)
    attorney_gate_items: list[str] = Field(default_factory=list)
    # For an RFA request, the proposed Rule 36 disposition (plan P-28 #3); ``None``
    # for ROG/RFP drafts. Seeds the ``rfa_disposition`` attorney gate.
    rfa_disposition: RfaDisposition | None = None
    self_assessment: str


class CritiqueOutput(StrictModel):
    """A Partner review or an Opposing-Counsel attack on a draft."""

    verdict: Literal["approve", "revise"]
    critiques: list[str] = Field(default_factory=list)
    instructions: list[str] = Field(default_factory=list)
    self_assessment: str


class ObjectionRuling(StrictModel):
    """One judge's ruling on whether a single objection survives a motion to compel."""

    objection_basis: str
    would_objection_survive: bool
    reasoning: str
    persuasion_notes: str


class JudgeOutput(StrictModel):
    """A judge-panel member's rulings across a request's objections (thin mode)."""

    rulings: list[ObjectionRuling] = Field(default_factory=list)
    self_assessment: str


class NarrativeAssessment(StrictModel):
    disposition: Literal["supported", "revise", "not_supported"]
    reasons: list[str] = Field(min_length=1)
    limitations: list[str] = Field(min_length=1)
    self_assessment: str = Field(min_length=1)

    @field_validator("reasons", "limitations")
    @classmethod
    def nonempty_reasons(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("assessment reasons and limitations must be substantive")
        return values


class JurorOutput(StrictModel):
    """A bounded lay-reader signal, never a legal conclusion or outcome prediction."""

    comprehension_score: int = Field(ge=1, le=5)
    persuasion_score: int = Field(ge=1, le=5)
    confusion_points: list[str] = Field(default_factory=list)
    credibility_concerns: list[str] = Field(default_factory=list)
    directional_only: Literal[True] = True
    self_assessment: str


class CriterionScore(StrictModel):
    """One rubric-judge score for a single (correctness) criterion, 0-5."""

    criterion_id: str
    score: int = Field(ge=0, le=5)
    evidence: str


class RubricScoreOutput(StrictModel):
    """A rubric judge's numeric scores against the injected LOCKED rubric.

    Only *correctness* criteria are scored here — presence criteria are checked
    deterministically in code and never sent to the judge (plan D6/D7).
    """

    scores: list[CriterionScore] = Field(default_factory=list)
    overall_notes: str
    self_assessment: str


class CiteCheckOutput(StrictModel):
    """Whether exact supplied authority passages support one attributed proposition."""

    status: Literal["supported", "unsupported", "ambiguous"]
    evidence_passage_ids: list[str] = Field(default_factory=list)
    reasoning: str
    self_assessment: str


# The one place schema names bind to models. Drivers/validators look up here.
OUTPUT_SCHEMAS: dict[str, type[StrictModel]] = {
    SCHEMA_DRAFT: DraftOutput,
    SCHEMA_CRITIQUE: CritiqueOutput,
    SCHEMA_JUDGE: JudgeOutput,
    SCHEMA_NARRATIVE: NarrativeAssessment,
    SCHEMA_JUROR: JurorOutput,
    SCHEMA_RUBRIC: RubricScoreOutput,
    SCHEMA_CITE_CHECK: CiteCheckOutput,
}

TurnOutput = (
    DraftOutput
    | CritiqueOutput
    | JudgeOutput
    | NarrativeAssessment
    | JurorOutput
    | RubricScoreOutput
    | CiteCheckOutput
)


class TurnRecord(SnapshotModel):
    """A completed turn: its spec, the validated output (as a dict), the gate
    results it cleared, and when it landed."""

    spec: TurnSpec
    output: SnapshotObject
    gate_results: SnapshotSequence[GateResult] = Field(default_factory=tuple)
    completed_at: str


class DiscardedTurn(StrictModel):
    """The outcome of a derailed turn — recorded, counter-capped, never repaired."""

    turn_id: str
    reason: str
    attempt: int


class AttentionBlocker(StrictModel):
    """One reason a ``needs_attention`` run may not simply be reopened — a derived
    view (folded from the journal), never persisted.

    ``kind`` is ``counter_capped_turn`` for a turn that burned its whole retry budget
    and still has no completed record. A ``needs_attention`` run with *no* blockers was
    halted by the driver (auth / repeated provider failure), which the journal cannot
    prove fixed but which also leaves nothing in the run itself to clear — so it
    reopens on the operator's logged reason alone.
    """

    kind: Literal["counter_capped_turn"]
    ref: str
    detail: str
