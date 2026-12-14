# ADR-0025 — Bind hosted HTTP identity to issuer-signed access tokens

**Status:** accepted · **Context docs:** [04](../04-agent-interface.md), [06](../06-audit-privacy-security.md), [07](../07-operations.md)

## Decision

REST and streamable HTTP MCP support an OIDC issuer's JWT access tokens through a
shared verifier. A deployment pins one HTTPS issuer, one resource audience, the
issuer's public signing keys, and an exact claim-value-to-principal map. HTTP
startup rejects configurations that mix this mode and the static credentials from
[ADR-0020](0020-fail-closed-hosted-authentication.md). The existing mode remains
available to deployments using its original credential and delegation contract.

The verifier accepts RS256 access tokens with an access-token type and a known
key ID. It requires the configured issuer and single audience, subject, issued-at
and expiration times, and a token ID. Tokens expire within one hour. Invalid or unavailable configuration,
revoked token IDs, and missing mappings cause authentication to fail. Issuer
client-credentials tokens map issuer subjects to exact system principals and have a five-minute
maximum lifetime. MCP accepts agent principals.

An agent acting for a user presents signed user and session claims. The current
request must carry the matching session, and the deployment must grant the
exact actor/user pair. In the worked Slack scenario, Sage's issuer-signed
delegation for Dana in the deploy thread authorizes the same pair on REST and
MCP. Memoramum still checks access for both principals. A session is an
application flow identifier. Transports do not bind the bearer to its presenter.

## Alternatives considered

Automatic issuer discovery and remote JWKS fetch simplify publisher rotation
but introduce a runtime dependency and a second policy for stale keys. A separate
token exchange service could issue Memoramum credentials but adds another
credential issuer and signing-key lifecycle.

## Why issuer-signed credentials win here

Both facades enforce one credential policy and keep the existing scope and
principal model. Operators can replace keys, maps, and token-ID revocations in
one atomic deployment update without restarting replicas.

## Costs accepted

Operators distribute an issuer's current public keys and revocations to every
replica. A rollout delay creates a corresponding revocation delay. A bearer
remains replayable within its permitted session until it expires or its ID is
revoked. Hosted deployments need TLS and a trusted issuer configured to issue
the access-token profile. See the [deployment guide](../../deploy/identity.md).
