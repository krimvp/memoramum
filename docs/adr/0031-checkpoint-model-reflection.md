# ADR-0031 — Checkpoint completed reflection batches per scope

**Status:** accepted · **Context docs:** [02](../02-data-model.md), [07](../07-operations.md)

## Decision

For model reflection, persist one SHA-256 digest per scope over the ordered
eligible episodic IDs, model name, reflector version and minimum cluster size.
Commit that digest with the proposals, including a successful empty result.
Serialize competing reflection transactions for a scope. Skip a batch that
matches the most recent success. A changed batch can still cite the same
source subset, so suppress identical outstanding confirmation requests.

## Alternatives considered

A single global timestamp cannot distinguish a failed scope from a completed
one. Saving prompt and response text creates extra private copies. Repeating
every model request on each pass spends money and can create new answers on
unchanged inputs.

## Why this checkpoint wins here

Episodic evidence is immutable. New evidence from Sage changes the batch
without requiring a content cache. A failure on Marge's scope leaves only
unfinished or changed batches needing new calls. Cleanup jobs still run.

## Costs accepted

Only the latest bounded window is considered. New evidence can displace an
older row before it is examined. Use versioned model names and increment the
reflector version for changed prompts. An endpoint change under an identical
model name or a policy-only change does not replay a successful batch. A crash
after provider execution but before commit can repeat that external call.
