# ADR-0020 — Require explicit authentication and delegation for hosted HTTP

**Status:** accepted · **Context docs:** [04](../04-agent-interface.md), [06](../06-audit-privacy-security.md), [07](../07-operations.md)

## Decision

`MEMORAMUM_ENV` selects `development` (default) or `production`. Production requires an explicit database connection string and a dedicated erasure-attestation key. Both HTTP factories require valid principal-bound bearer credentials, and streamable HTTP MCP accepts only agent principals and requires a `Host` allowlist with DNS rebinding protection. Production keeps probe responses minimal and serves REST without OpenAPI or interactive API docs. The deployment terminates TLS before serving either facade to callers.

The actor comes from exactly one bearer credential. Headers and the REST context block body may repeat identity only with matching values. A production `on_behalf_of` assertion requires an exact `agent:<id>=user:<id>` grant in `MEMORAMUM_DELEGATIONS`. The empty list denies all delegated calls. Both principals still pass [doc 05 §4](../05-policy.md) access checks. Stdio retains its trusted launcher, and development retains the loopback header shim and the existing harness assumptions when the delegation allowlist is empty. This revises the hosted behavior of [ADR-0014](0014-bearer-token-rest-auth.md) and [ADR-0015](0015-remote-mcp-streamable-http.md).

Accept the database connection string, token map, and signing key directly or from mounted secret files using the corresponding `_FILE` variables. Validate configuration before serving. Reject conflicting secret sources, duplicate bearer credentials, and malformed identities without including their values in errors. Use a separate signing key and issue distinct credentials per actor.

## Alternatives considered

- **Implicit configuration based on token presence.** A missing token secret inadvertently enables caller-asserted identity, including through an app factory started outside the CLI.
- **Forward arbitrary user assertions from authenticated harnesses.** A compromised harness can claim any confirmer identity its calls can reach through policy. An exact actor-to-user grant bounds that authority.
- **Federated identity and per-user delegation tokens.** These can establish session identity and enable finer-grained revocation. They introduce identity-provider and token-exchange dependencies beyond this single-organization deployment.

## Why explicit production configuration wins here

The same boundary applies regardless of how an HTTP process starts. Every hosted audit actor is credential-bound, and deployment configuration limits the users an agent may represent. Mountable secrets fit both a single-host deployment and a managed runtime without changing the authentication protocol.

## Costs accepted

Rotation and delegation changes require configuration updates and restart. The hosting edge owns TLS and request log privacy. A delegation grant authorizes the harness to assert a user for its actor. Establishing that the user is present and carrying the active flow correctly are still harness responsibilities.
