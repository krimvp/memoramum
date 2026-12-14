# ADR-0026 — Use opt-in OpenAI-compatible model endpoints

**Status:** accepted · **Context docs:** [04](../04-agent-interface.md), [06](../06-audit-privacy-security.md), [07](../07-operations.md).

## Decision

Embedder, extractor and reflector each accept an independently configured
`openai` provider. Use the same HTTP contracts for hosted and locally served
models. Continue to accept lexical and literal retrieval and disabled background
learning as hosted defaults. A configured embedding space has exactly 1536
dimensions.

Extraction selects verbatim statements from one numbered episode at a time.
Reflection synthesizes semantic or procedural candidates with verifiable quotes
from at least the configured minimum number of distinct episodic memories.
The response cannot supply real IDs, scope, subjects, justification, trust or
status. Reflection inherits categories and subjects from cited memories.
All proposals use the normal write pipeline and provenance rules.

## Alternatives considered

Vendor-specific clients enable richer provider features and couple each deployment
to a provider. Storing external model results directly would duplicate the write
pipeline's policy, PII and provenance checks.

## Why this decision wins here

Existing provider interfaces keep model calls outside the core storage rules.
Scope-local batches and evidence verification keep provenance within the rows
presented to the model. Extraction output, provenance and receipts still commit
together. A model failure remains visible without consuming the affected batch.

## Costs accepted

The endpoint is a trusted processor for the inputs it receives. Reflection quotes
establish evidence linkage. Factual entailment and resistance to poisoning remain
model-quality concerns. Switching the embedding model requires rebuilding stored
vectors and recalibrating distance thresholds. Batch and text bounds limit both
cost and the context the model can use. See the [provider guide](../../deploy/models.md).
