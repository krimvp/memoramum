# OpenAI-compatible model providers

Enable each provider independently for the service and worker processes that
use it. Keep the same embedding endpoint and model across every process that
reads or writes embeddings for the deployment.

| Function | Selector | Configuration prefix | Endpoint |
|---|---|---|---|
| Embedding | `MEMORAMUM_EMBEDDER=openai` | `MEMORAMUM_EMBEDDING` | `/embeddings` |
| Extraction | `MEMORAMUM_EXTRACTOR=openai` | `MEMORAMUM_EXTRACTION` | `/chat/completions` |
| Reflection | `MEMORAMUM_REFLECTOR=openai` | `MEMORAMUM_REFLECTION` | `/chat/completions` |

For each selected provider set the prefix plus these suffixes.

| Suffix | Value |
|---|---|
| `_MODEL` | Exact serving model name or pinned revision |
| `_BASE_URL` | API root including its version path, such as `https://api.openai.com/v1` or `http://127.0.0.1:8000/v1` |
| `_API_KEY_FILE` | Path to a mounted bearer secret when the endpoint requires one. The mutually exclusive `_API_KEY` sets the secret directly. |
| `_TIMEOUT_SECONDS` | Socket timeout, 10 seconds by default, up to 120 seconds |
| `_ALLOW_HTTP` | Set to `1` only for an endpoint on a trusted isolated network that requires cleartext HTTP and is outside loopback. HTTPS uses standard certificate validation. |

Local servers must support the same wire contract. The embedding endpoint must
return one indexed 1536-dimensional float vector per request. Chat endpoints
must support JSON object response format, `max_tokens`, and `temperature`,
and return exactly one complete text choice. Model responses must meet the
same validation rules with either hosting option. Responses over 256 KiB are
rejected. Redirects and environment HTTP proxies are disabled.

Treat the selected endpoint as a trusted processor. Embeddings send the prepared
memory content on writes and caller-supplied query or focus on reads. Extraction
sends policy-stored episode content, which can include verbatim messages.
Reflection sends stored episodic memory content. Approve access, residency,
retention and training terms for all such inputs before enabling a hosted
endpoint. Use a private local endpoint when that is how the deployment meets its
data handling requirements.

Extraction processes up to 24 episodes per due scope and shows the model the
first 2,000 characters per episode. It records a receipt after successful
processing, including when there are zero candidates. Reflection considers up
to the 24 most recently recorded eligible episodic memories per scope under the
same text limit. It verifies quoted evidence against those inputs and inherits
subjects and categories from the cited memories. Source visibility, write
policy and staged learning still apply. Quoted evidence does not establish
that a reflective summary is factually entailed by the cited text.

Successful reflection stores a per-scope [checkpoint](../docs/adr/0031-checkpoint-model-reflection.md)
in the same transaction. Use versioned model names. The latest 24 eligible
source IDs, reflector version, minimum cluster size and model name determine
whether another request is due. Changing an endpoint alone keeps the existing
checkpoint. A failed batch is retried and does not block cleanup or other scopes.

The application makes one request per embedding or background batch. It
does not retry HTTP requests internally. Worker scheduling retries a failed job,
and failed extraction batches retain their owed episodes. A failed embedding
cannot commit a partial write or silently substitute another vector space.

## Rebuild stored embeddings

Rebuild existing vectors when moving to a different embedding model or changing
the configuration that defines its vector space. The same command backfills rows
stored while the embedding provider was disabled.

1. Back up the database and drain then stop REST, MCP, workers, and other readers
   and writers. Keep them stopped until the rebuild commits and every process
   uses the new configuration.
2. Run `python -m memoramum.reembed` with the deployment's database credentials,
   `MEMORAMUM_EMBEDDER=openai` and the target endpoint settings. Use a database
   role that can read and update memories and acquire an exclusive lock on
   memories and quarantine items. `--batch-size N` controls the database keyset
   page size. Provider calls are one memory per request.
3. Restart the processes with the target provider and check retrieval.
   Recalibrate cosine admission and anomaly settings against the new space.

The command takes exclusive table locks immediately or fails before sending
content. It commits the entire replacement in one transaction. A provider or
database error rolls back all replacements, so the prior configuration can
still use its original vectors. Rebuilds can take substantial time and generate
WAL proportional to the affected tables and indexes. Expired, tombstoned and
currently quarantined content is never submitted. The rebuild clears any old
vectors on those rows. If quarantine is subsequently resolved, those rows
participate in lexical and literal retrieval until backfilled.

Decision record [ADR-0026](../docs/adr/0026-openai-compatible-models.md).
