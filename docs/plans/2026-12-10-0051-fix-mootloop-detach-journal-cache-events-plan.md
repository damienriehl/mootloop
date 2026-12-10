---
title: Keep journal reads faithful to persisted events - Plan
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Keep journal reads faithful to persisted events - Plan

## Goal Capsule

Every fresh read and fold of a journal reflects its persisted events, even after a caller edits an earlier result. Deep-copy events at the public read boundary (KTD1). Follow the task and `AGENTS.md` in the assigned worktree. The worker delivers local commits and test evidence. The orchestrator owns integration.

## Product Contract

### Summary

Callers can edit returned events without affecting later journal reads.

### Problem Frame

The cache introduced in `2a7d7a75` verifies the persisted bytes. Its shallow list copies share mutable Pydantic models with callers. An edit can therefore change subsequent reads and folds while the file remains intact.

### Requirements

- R1. Isolate returned events and nested records on cold reads, cache hits, and reads that extend a cached prefix.
- R2. Keep incremental JSON validation for appends, reuse the verified prefix when bytes are identical, ignore torn tails on reads, and reparse rewritten prefixes.

## Planning Contract

KTD1. Let the cache own the parsed event models and use Pydantic deep copies when returning events. Existing stage and queue code uses the same copy operation. Keep the snapshot, digest, and offset handling in the current reader.

## Implementation Units

### U1. Isolate returned journal events

**Goal.** Keep persisted events authoritative on every read (R1, R2).

**Files.** `tests/unit/test_journal.py` and `src/mootloop/journal.py`.

**Approach.** Start with regression tests against the current reader. Deep-copy each model at the return boundary after storing the parsed prefix.

**Test scenarios.** Use temporary synthetic journals. On cold and warm paths, edit a top-level field and a nested turn record. Also edit the result of a read that extended the cached prefix after an append. Read identical bytes again and fold them to check that all persisted values win. Reuse the existing tests for incremental validation, torn tails, and rewritten prefixes.

**Verification.** Observe the expected failures before implementation and pass the journal suite after the fix.

## Verification Contract

Run the targeted journal suite and the documented `make check` gates using the installed Python environment offline. Run the documented frontend checks with the installed dependencies. Compare any failing gate against the base and record the results.

## Definition of Done

Cold and warm mutation regressions pass, incremental validation and existing recovery tests pass, and the worktree contains the plan, focused commits, and the untracked worker report.
