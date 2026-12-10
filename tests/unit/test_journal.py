"""Journal append/read/fold + torn-line recovery + idempotent turn bodies.

Also covers the FE-1 read-only `tail_events` writer-safety contract and the FD-6
two-process append gate (concurrent ``append`` never tears a line)."""

from __future__ import annotations

import multiprocessing as mp
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from mootloop import journal
from mootloop.errors import JournalIntegrityError
from mootloop.journal import (
    _EVENT_ADAPTER,
    append,
    clear_cache,
    fold,
    journal_path,
    read_events,
    tail_events,
    turn_body_path,
    write_turn_body,
)
from mootloop.models.events import (
    RunEnqueued,
    RunFinished,
    RunPaused,
    RunResumed,
    RunStarted,
    SpendRecorded,
    StageStarted,
    TurnCompleted,
    TurnDiscarded,
    TurnIntent,
)
from mootloop.models.gates import GatePass
from mootloop.models.run import DraftOutput, PersonaName, TurnRecord, TurnSpec

RUN = "discovery-responses-20260711000000"


def _started() -> RunStarted:
    return RunStarted(
        run_id=RUN,
        matter_id="acme-v-widgets",
        task="discovery-responses",
        rubric_version="discovery-responses-v1.0",
        config_digest="abc123",
    )


def _turn_record(turn_id: str) -> TurnRecord:
    spec = TurnSpec(
        turn_id=turn_id,
        run_id=RUN,
        persona=PersonaName.ASSOCIATE,
        stage="associate_draft",
        output_schema_name="draft",
    )
    output = DraftOutput(response_text="A response.", self_assessment="ok").model_dump()
    return TurnRecord(
        spec=spec,
        output=output,
        gate_results=[GatePass(gate="degeneracy")],
        completed_at="2026-07-11T01:00:00+00:00",
    )


def test_append_read_roundtrip(tmp_path: Path) -> None:
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, StageStarted(stage="associate_draft"))
    append(tmp_path, RUN, TurnCompleted(record=_turn_record(f"{RUN}-t0000")))
    events = read_events(tmp_path, RUN)
    assert len(events) == 3
    assert isinstance(events[0], RunStarted)
    assert isinstance(events[2], TurnCompleted)


def test_journal_append_fsyncs_file_and_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    original = os.fsync

    def tracked(fd: int) -> None:
        calls.append(fd)
        original(fd)

    monkeypatch.setattr(os, "fsync", tracked)
    append(tmp_path, RUN, _started())
    assert len(calls) == 2  # journal bytes, then its parent directory entry
    append(
        tmp_path,
        RUN,
        RunEnqueued(item_id="run:acme-v-widgets:r1", payload_sha256="0" * 64),
    )
    assert len(calls) == 4  # the shared persistence primitive reasserts both


def test_fold_derives_state(tmp_path: Path) -> None:
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, StageStarted(stage="partner_loop"))
    append(tmp_path, RUN, TurnCompleted(record=_turn_record(f"{RUN}-t0000")))
    append(tmp_path, RUN, TurnDiscarded(turn_id=f"{RUN}-t0001", reason="bad json", attempt=1))
    append(
        tmp_path,
        RUN,
        SpendRecorded(
            turn_id=f"{RUN}-t0000",
            input_tokens=100,
            cache_read=0,
            cache_write=0,
            output_tokens=50,
            model="fake",
            usd_equiv=0.5,
        ),
    )
    state = fold(read_events(tmp_path, RUN))
    assert state.run_id == RUN
    assert state.matter_id == "acme-v-widgets"
    assert state.current_stage == "partner_loop"
    assert state.is_completed(f"{RUN}-t0000")
    assert state.discarded[f"{RUN}-t0001"] == 1
    assert state.total_spend_usd == 0.5
    assert not state.finished


def test_fold_finished_status(tmp_path: Path) -> None:
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, RunFinished(status="finished"))
    state = fold(read_events(tmp_path, RUN))
    assert state.status == "finished"
    assert state.finished


def test_fold_deterministic_across_serialize_roundtrip(tmp_path: Path) -> None:
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, TurnCompleted(record=_turn_record(f"{RUN}-t0000")))
    events = read_events(tmp_path, RUN)
    first = fold(events)
    second = fold(read_events(tmp_path, RUN))
    assert first.model_dump() == second.model_dump()


def test_torn_final_line_recovered(tmp_path: Path) -> None:
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, TurnCompleted(record=_turn_record(f"{RUN}-t0000")))
    # Simulate a crash mid-append: a partial JSON line with no newline.
    path = journal_path(tmp_path, RUN)
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"kind": "turn_completed", "record": {"spec"')
    original = path.read_bytes()
    events = read_events(tmp_path, RUN)
    assert len(events) == 2  # torn line dropped, valid prefix kept
    assert path.read_bytes() == original  # readers never repair a live writer's tail
    # The next writer repairs the tail before appending.
    append(tmp_path, RUN, RunFinished(status="finished"))
    events2 = read_events(tmp_path, RUN)
    assert len(events2) == 3
    assert isinstance(events2[-1], RunFinished)


def test_write_turn_body_is_idempotent(tmp_path: Path) -> None:
    record = _turn_record(f"{RUN}-t0000")
    persisted = write_turn_body(tmp_path, RUN, record)
    path = turn_body_path(tmp_path, RUN, f"{RUN}-t0000")
    assert persisted == record
    original = path.read_text(encoding="utf-8")
    assert write_turn_body(tmp_path, RUN, record) == record
    assert path.read_text(encoding="utf-8") == original

    # A crash after sidecar publication can retry with a later wall clock; the
    # original completion instant remains authoritative and the bytes stay untouched.
    later = record.model_copy(update={"completed_at": "2099-01-01T00:00:00+00:00"})
    assert write_turn_body(tmp_path, RUN, later) == record
    assert path.read_text(encoding="utf-8") == original

    # A substantively different result for the same turn id must still fail.
    mutated = record.model_copy(update={"output": {"response_text": "different"}})
    with pytest.raises(JournalIntegrityError, match="conflicting write-once turn body"):
        write_turn_body(tmp_path, RUN, mutated)
    assert path.read_text(encoding="utf-8") == original


def test_read_missing_journal_is_empty(tmp_path: Path) -> None:
    assert read_events(tmp_path, "nope") == []
    assert fold([]).status == "running"


def test_fold_pause_resume(tmp_path: Path) -> None:
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, RunPaused(reason="capacity"))
    paused = fold(read_events(tmp_path, RUN))
    assert paused.status == "paused"
    assert paused.finished  # not schedulable now
    assert not paused.is_terminal  # but NOT complete for good
    append(tmp_path, RUN, RunResumed())
    resumed = fold(read_events(tmp_path, RUN))
    assert resumed.status == "running"
    assert not resumed.finished


def test_is_terminal_only_for_complete_states() -> None:
    from mootloop.models.events import RunState

    for status in ("finished", "needs_attention", "capped"):
        assert RunState(status=status).is_terminal
    for status in ("running", "paused", "checkpoint", "needs_decisions"):
        assert not RunState(status=status).is_terminal


def test_fold_completion_without_usage_retains_reservation(tmp_path: Path) -> None:
    turn_id = f"{RUN}-t0000"
    append(tmp_path, RUN, _started())
    append(
        tmp_path,
        RUN,
        TurnIntent(
            turn_id=turn_id, model="fake", billing_mode="subscription", max_plausible_usd=1.25
        ),
    )
    pending = fold(read_events(tmp_path, RUN))
    assert pending.pending_intents == {turn_id: 1.25}
    # Completion proves output persistence, not settlement of the provider charge.
    append(tmp_path, RUN, TurnCompleted(record=_turn_record(turn_id)))
    reconciled = fold(read_events(tmp_path, RUN))
    assert reconciled.pending_intents == {turn_id: 1.25}


def test_fold_turn_intent_reconciles_on_spend(tmp_path: Path) -> None:
    turn_id = f"{RUN}-t0000"
    append(tmp_path, RUN, _started())
    append(
        tmp_path,
        RUN,
        TurnIntent(turn_id=turn_id, model="fake", billing_mode="api", max_plausible_usd=2.0),
    )
    append(
        tmp_path,
        RUN,
        SpendRecorded(
            turn_id=turn_id,
            input_tokens=10,
            cache_read=0,
            cache_write=0,
            output_tokens=5,
            model="fake",
            usd_equiv=0.0,
        ),
    )
    assert fold(read_events(tmp_path, RUN)).pending_intents == {}


def test_tail_events_incremental(tmp_path: Path) -> None:
    path = journal_path(tmp_path, RUN)
    append(tmp_path, RUN, _started())
    events, offset = tail_events(path)
    assert len(events) == 1
    assert isinstance(events[0], RunStarted)
    assert offset == path.stat().st_size
    # A second read from the offset yields nothing until more is appended.
    assert tail_events(path, offset) == ([], offset)
    append(tmp_path, RUN, RunFinished(status="finished"))
    more, offset2 = tail_events(path, offset)
    assert len(more) == 1
    assert isinstance(more[0], RunFinished)
    assert offset2 == path.stat().st_size


def test_tail_events_preserves_torn_tail_then_advances(tmp_path: Path) -> None:
    """N complete lines + a torn (newline-less) final line: tail returns the N complete
    events, leaves the torn bytes ON DISK for the writer (never truncates), and — once
    the writer completes the line — advances from the saved offset to the new event."""
    path = journal_path(tmp_path, RUN)
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, StageStarted(stage="associate_draft"))
    complete_size = path.stat().st_size

    # A crash mid-append: the first half of a valid RunFinished line, no newline.
    half = '{"kind": "run_finished", "st'
    rest = 'atus": "finished"}\n'
    with path.open("a", encoding="utf-8") as handle:
        handle.write(half)

    events, offset = tail_events(path, 0)
    assert len(events) == 2  # only the two complete lines parse
    assert offset == complete_size  # offset stops before the torn bytes
    # Neither reader truncates the writer's incomplete tail.
    assert path.stat().st_size == complete_size + len(half.encode("utf-8"))

    # The writer finishes the interrupted line; tailing from the saved offset advances.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(rest)
    more, offset2 = tail_events(path, offset)
    assert len(more) == 1
    assert isinstance(more[0], RunFinished)
    assert offset2 == path.stat().st_size


def test_tail_events_missing_file(tmp_path: Path) -> None:
    assert tail_events(tmp_path / "runs" / "nope" / "journal.jsonl", 7) == ([], 7)


# --- two-process append gate (plan FD-6) ------------------------------------

_APPEND_PROCS = 4
_APPEND_PER_PROC = 15


def _append_worker(vault: str, run_id: str, prefix: str, count: int) -> None:
    for i in range(count):
        append(
            vault,
            run_id,
            TurnDiscarded(turn_id=f"{prefix}-{i}", reason="hammer", attempt=1),
        )


def test_concurrent_appends_never_tear_a_line(tmp_path: Path) -> None:
    ctx = mp.get_context("fork")
    procs = [
        ctx.Process(target=_append_worker, args=(str(tmp_path), RUN, f"p{p}", _APPEND_PER_PROC))
        for p in range(_APPEND_PROCS)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=30)
        assert proc.exitcode == 0

    # read_events validates every line; an interleaved/torn append would raise here.
    events = read_events(tmp_path, RUN)
    discarded = [e for e in events if isinstance(e, TurnDiscarded)]
    assert len(discarded) == _APPEND_PROCS * _APPEND_PER_PROC
    turn_ids = {e.turn_id for e in discarded}
    assert len(turn_ids) == _APPEND_PROCS * _APPEND_PER_PROC  # none lost or duplicated


def test_fold_carries_discard_detail_for_retry_feedback(tmp_path: Path) -> None:
    """A discard's detail replays into state so the retry prompt can self-correct;
    detail-less events (the pre-field journal shape) fold without an entry."""
    append(tmp_path, RUN, _started())
    append(
        tmp_path,
        RUN,
        TurnDiscarded(
            turn_id=f"{RUN}-t0001",
            reason="schema-invalid: 1 error(s)",
            attempt=1,
            detail="rulings.0.verdict: Extra inputs are not permitted",
        ),
    )
    append(tmp_path, RUN, TurnDiscarded(turn_id=f"{RUN}-t0002", reason="degenerate: x", attempt=1))
    state = fold(read_events(tmp_path, RUN))
    assert state.discard_details[f"{RUN}-t0001"] == (
        "rulings.0.verdict: Extra inputs are not permitted"
    )
    assert f"{RUN}-t0002" not in state.discard_details


# --- incremental reads (the quadratic re-fold) ------------------------------


class _CountingAdapter:
    """Wraps the event TypeAdapter to count the bytes actually re-validated."""

    def __init__(self) -> None:
        self.bytes = 0

    def validate_json(self, data: bytes | str, *, context=None):  # type: ignore[no-untyped-def]
        self.bytes += len(data)
        return _EVENT_ADAPTER.validate_json(data, context=context)

    def dump_json(self, obj: object) -> bytes:
        return _EVENT_ADAPTER.dump_json(obj)  # type: ignore[arg-type]


def _parsed_bytes(monkeypatch: pytest.MonkeyPatch) -> _CountingAdapter:
    counter = _CountingAdapter()
    monkeypatch.setattr(journal, "_EVENT_ADAPTER", counter)
    return counter


@pytest.mark.parametrize("cache_state", ["cold", "warm", "append"])
def test_read_events_isolates_cached_events(tmp_path: Path, cache_state: str) -> None:
    turn_id = f"{RUN}-t0000"
    started = _started()
    completed = TurnCompleted(record=_turn_record(turn_id))
    append(tmp_path, RUN, started)
    if cache_state == "append":
        read_events(tmp_path, RUN)
    append(tmp_path, RUN, completed)
    if cache_state == "warm":
        read_events(tmp_path, RUN)

    events = read_events(tmp_path, RUN)
    read_started, read_completed = events
    assert isinstance(read_started, RunStarted)
    assert isinstance(read_completed, TurnCompleted)
    with pytest.raises(ValidationError, match="frozen_instance"):
        read_started.task = "edited task"
    with pytest.raises(ValidationError, match="frozen_instance"):
        read_completed.record.completed_at = "2099-01-01T00:00:00+00:00"
    with pytest.raises(TypeError):
        read_completed.record.output["response_text"] = "edited response"
    supplied_fields = read_started.model_dump(exclude_unset=True)
    read_started.model_fields_set.clear()
    assert read_started.model_dump(exclude_unset=True) == supplied_fields
    events.clear()

    reread = read_events(tmp_path, RUN)
    assert reread[0] is read_started
    assert reread[1] is read_completed
    assert [event.model_dump(mode="json") for event in reread] == [
        event.model_dump(mode="json") for event in (started, completed)
    ]
    state = fold(reread)
    assert state.task == started.task
    assert state.completed_turns[turn_id] is read_completed.record


def test_cached_turn_payloads_are_recursively_read_only(tmp_path: Path) -> None:
    record = _turn_record(f"{RUN}-t0000")
    record.spec.prompt_context["facts"] = [{"text": "original fact"}]
    record.output["objections"] = [{"text": "original objection"}]
    append(tmp_path, RUN, TurnCompleted(record=record))

    event = read_events(tmp_path, RUN)[0]
    assert isinstance(event, TurnCompleted)
    cached = event.record
    with pytest.raises(TypeError):
        cached.spec.prompt_context["facts"][0]["text"] = "edited fact"
    with pytest.raises(TypeError):
        cached.output["objections"][0] = {}
    with pytest.raises(TypeError):
        cached.output["objections"][0]["text"] = "edited objection"
    assert isinstance(cached.gate_results, tuple)
    assert isinstance(cached.gate_results[0].findings, tuple)

    editable = cached.model_copy(deep=True)
    editable.output["objections"][0]["text"] = "local edit"
    assert cached.model_dump(mode="json") == record.model_dump(mode="json")


def test_repeated_reads_parse_only_the_appended_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn folds the journal ~10 times; re-parsing it whole each time is quadratic.

    Doubling the run's length quadrupled the bytes re-validated, which is a scaling
    defect for exactly the long drains this tool is for.
    """
    clear_cache()
    append(tmp_path, RUN, _started())
    for i in range(20):
        append(tmp_path, RUN, TurnCompleted(record=_turn_record(f"{RUN}-t{i:04d}")))
    size = journal_path(tmp_path, RUN).stat().st_size

    read_events(tmp_path, RUN)  # prime: this one legitimately parses everything
    counter = _parsed_bytes(monkeypatch)
    for _ in range(10):
        events = read_events(tmp_path, RUN)
    assert len(events) == 21  # same answer as a full parse
    assert counter.bytes == 0  # ...for none of the bytes re-read

    # One more event: only THAT line is parsed, not the 21 before it.
    append(tmp_path, RUN, RunFinished(status="finished"))
    events = read_events(tmp_path, RUN)
    assert len(events) == 22
    assert counter.bytes < size / 10


def test_cached_prefix_is_reverified_against_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache may never answer for bytes the file no longer has.

    Another process truncating a torn tail, or any rewrite, has to force a full
    reparse — the journal is the audit record, and a stale prefix would let a run
    fold from events that are no longer on disk.
    """
    clear_cache()
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, TurnCompleted(record=_turn_record(f"{RUN}-t0000")))
    assert len(read_events(tmp_path, RUN)) == 2  # prime the cache

    # Rewrite the file behind our back with a DIFFERENT, longer history.
    path = journal_path(tmp_path, RUN)
    path.unlink()
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, RunPaused(reason="manual"))
    append(tmp_path, RUN, RunResumed())

    events = read_events(tmp_path, RUN)
    assert [type(e) for e in events] == [RunStarted, RunPaused, RunResumed]


def test_cached_prefix_detects_same_length_rewrite_before_its_final_anchor(tmp_path: Path) -> None:
    """A rewrite cannot hide outside the small tail previously used as an anchor."""
    clear_cache()
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, RunPaused(reason="manual"))
    append(tmp_path, RUN, TurnCompleted(record=_turn_record(f"{RUN}-t0000")))
    primed = read_events(tmp_path, RUN)
    assert isinstance(primed[1], RunPaused)
    assert primed[1].reason == "manual"

    path = journal_path(tmp_path, RUN)
    original = path.read_bytes()
    rewritten = original.replace(b'"reason":"manual"', b'"reason":"review"', 1)
    assert len(rewritten) == len(original)
    assert rewritten[-64:] == original[-64:]
    path.write_bytes(rewritten)

    refreshed = read_events(tmp_path, RUN)
    assert isinstance(refreshed[1], RunPaused)
    assert refreshed[1].reason == "review"


def test_cache_digest_and_events_come_from_one_file_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent rewrite cannot pair old parsed events with the new bytes' digest."""
    clear_cache()
    append(tmp_path, RUN, _started())
    append(tmp_path, RUN, RunPaused(reason="manual"))
    path = journal_path(tmp_path, RUN)
    original = path.read_bytes()
    rewritten = original.replace(b'"reason":"manual"', b'"reason":"review"', 1)
    assert len(rewritten) == len(original)

    class _RewriteAfterSnapshotAdapter:
        def __init__(self) -> None:
            self.rewritten = False

        def validate_json(self, data: bytes | str, *, context=None):  # type: ignore[no-untyped-def]
            if not self.rewritten:
                self.rewritten = True
                path.write_bytes(rewritten)
            return _EVENT_ADAPTER.validate_json(data, context=context)

        def dump_json(self, obj: object) -> bytes:
            return _EVENT_ADAPTER.dump_json(obj)  # type: ignore[arg-type]

    monkeypatch.setattr(journal, "_EVENT_ADAPTER", _RewriteAfterSnapshotAdapter())

    first = read_events(tmp_path, RUN)
    assert isinstance(first[1], RunPaused)
    assert first[1].reason == "manual"  # the coherent snapshot read before the rewrite

    refreshed = read_events(tmp_path, RUN)
    assert isinstance(refreshed[1], RunPaused)
    assert refreshed[1].reason == "review"


def test_cache_survives_a_torn_tail_truncation(tmp_path: Path) -> None:
    """The torn-tail path must leave the cache consistent with the truncated file."""
    clear_cache()
    append(tmp_path, RUN, _started())
    assert len(read_events(tmp_path, RUN)) == 1  # prime the cache
    path = journal_path(tmp_path, RUN)
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"kind": "turn_completed", "record": {"spec"')

    assert len(read_events(tmp_path, RUN)) == 1  # torn line remains uncommitted
    append(tmp_path, RUN, RunFinished(status="finished"))
    events = read_events(tmp_path, RUN)
    assert [type(e) for e in events] == [RunStarted, RunFinished]


def test_unterminated_final_line_is_uncommitted(tmp_path: Path) -> None:
    clear_cache()
    append(tmp_path, RUN, _started())
    path = journal_path(tmp_path, RUN)
    line = _EVENT_ADAPTER.dump_json(RunPaused(reason="manual")).decode("utf-8")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)  # complete JSON, no newline yet

    assert [type(e) for e in read_events(tmp_path, RUN)] == [RunStarted]
    # The writer finishes the line and appends the next event.
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    append(tmp_path, RUN, RunResumed())
    assert [type(e) for e in read_events(tmp_path, RUN)] == [RunStarted, RunPaused, RunResumed]


def test_reader_cannot_truncate_a_concurrent_recovery_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_cache()
    append(tmp_path, RUN, _started())
    path = journal_path(tmp_path, RUN)
    prefix = path.read_bytes()
    path.write_bytes(prefix + b'{"kind":')

    class RecoveryAdapter(_CountingAdapter):
        recovered = False

        def validate_json(self, data: bytes | str, *, context=None):  # type: ignore[no-untyped-def]
            if not self.recovered:
                self.recovered = True
                # A recovery writer commits after the reader took its snapshot.
                path.write_bytes(prefix)
                append(tmp_path, RUN, RunFinished(status="finished"))
            return super().validate_json(data, context=context)

    monkeypatch.setattr(journal, "_EVENT_ADAPTER", RecoveryAdapter())
    assert [type(event) for event in read_events(tmp_path, RUN)] == [RunStarted]
    assert [type(event) for event in read_events(tmp_path, RUN)] == [RunStarted, RunFinished]


def test_complete_corrupt_final_record_fails_without_mutation(tmp_path: Path) -> None:
    append(tmp_path, RUN, _started())
    path = journal_path(tmp_path, RUN)
    corrupted = path.read_bytes() + b'{"kind":"spend_recorded"}\n'
    path.write_bytes(corrupted)
    with pytest.raises(ValidationError):
        read_events(tmp_path, RUN)
    assert path.read_bytes() == corrupted


def test_append_repairs_parseable_uncommitted_tail(tmp_path: Path) -> None:
    append(tmp_path, RUN, _started())
    path = journal_path(tmp_path, RUN)
    with path.open("ab") as handle:
        handle.write(_EVENT_ADAPTER.dump_json(RunPaused(reason="manual")))
    append(tmp_path, RUN, RunFinished(status="finished"))
    assert [type(event) for event in read_events(tmp_path, RUN)] == [RunStarted, RunFinished]
