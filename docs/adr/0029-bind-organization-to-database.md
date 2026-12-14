# ADR-0029 — Bind each production database to one organization

**Status:** accepted · **Context docs:** [01](../01-concepts-and-scopes.md), [07](../07-operations.md)

## Decision

Use an independent database, credential set, access-token audience and application
release for each organization. The production migration binds its configured org
scope to a single protected row. It refuses to attach an existing database with a
different org scope or an incompatible binding. Verify the binding at connection
creation for the runtime pool and before scheduled work. Creation of another org
root is disallowed through the production API.

## Alternatives considered

- A shared schema with a tenant column requires changes to every reference,
  query, background task, index and cache key.
- Configuration alone permits a valid credential to reach an unintended database
  when a secret is copied between releases.

## Why isolated databases win here

Separate credentials and independent recovery preserve the existing one-org
policy model. A configuration mismatch is detected before serving data.

## Costs accepted

Provisioning, backups, upgrades and monitoring scale with organization count.
The check detects wiring mistakes. It depends on unique org IDs, trusted schema
owners and distinct credentials. No cross-organization requests are supported.
