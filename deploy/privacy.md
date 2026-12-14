# Privacy controls

Production defaults to structured local PII scanning. Validate the rules against representative text from each enabled surface before admitting traffic. Start with synthetic identifiers and review missed cases and false positives with the retention owner.

| Fixture | Expected action |
|---|---|
| `BSN: 123.456.782`, `DNI 12345678-Z`, `NIE X1234567L` | Block derived memory and omit the raw excerpt |
| `Wachtwoord: voorbeeld`, `contraseña: ejemplo` | Block derived memory and omit the raw excerpt |
| `020-5550100`, `612 345 678`, `person@example.test` | Redact from derived memory subject to contact policy and omit the raw excerpt |
| `@username` | Apply person visibility policy to derived memory and omit the raw excerpt |

Structured screening covers common credentials and contacts, labeled Dutch BSNs and Spanish DNI/NIE/NIF shapes, and checksum-valid unlabeled Spanish DNI/NIE. It has no name recognition or general PII classification. Unstructured personal details, other identifiers, and unsupported formatting may pass. Keep personal data and secrets out of external references and other metadata. Monitor decision counts and review sanitized findings. Never include scanned values in a validation report.

## Scheduled minimization

Configure the worker environment after applying the schema migration. Each limit is in UTC days. A value of zero disables the corresponding sweep, including for previously retained data.

| Environment variable | Default | Effect |
|---|---:|---|
| `MEMORAMUM_RAW_EPISODE_RETENTION_DAYS` | 0 | Clears raw excerpts by episode recording time |
| `MEMORAMUM_PENDING_ACTION_RETENTION_DAYS` | 0 | Expires unresolved requests and clears request text by creation time |
| `MEMORAMUM_PRIVACY_RETENTION_BATCH_SIZE` | 500 | Maximum rows of each type per run |
| `MEMORAMUM_RETENTION_INTERVAL_SECONDS` | 300 | Time between scheduled passes |

An enabled limit applies to existing rows. Review the oldest eligible rows and configure the window with the extraction and confirmation owners before enabling it. An excerpt beyond its deadline can expire before extraction. Resolved requests retain their resolution metadata and lose the payload, prompt, and any note at the same age as unanswered requests. Policy controls here are deployment-wide. Derived memory and its category-specific TTL follow the existing lifecycle rules.

Verify a scheduled run against `privacy_retention_receipts` by `run_id`. Each database receipt records the actor, object ID, configured age, cutoff, time, and disposition. Review the age of the oldest eligible row after rollout to catch backlogs that exceed the batch size. Receipts commit with the corresponding content changes. Database backups, storage snapshots, replicas, and external source systems require their own retention windows. Scheduled minimization does not constitute a subject erasure attestation. See [doc 06](../docs/06-audit-privacy-security.md).
