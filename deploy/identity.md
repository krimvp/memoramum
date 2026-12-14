# OIDC identity for hosted HTTP

Configure the issuer to mint JWT access tokens for a dedicated Memoramum
audience. Set `MEMORAMUM_OIDC_CONFIG_FILE` on each HTTP facade to its read-only
JSON configuration. Use distinct audiences for REST and MCP per organization.
Clear `MEMORAMUM_API_TOKENS` and
`MEMORAMUM_API_TOKENS_FILE`. Keep the production MCP Host allowlist and use TLS
for requests. See [ADR-0025](../docs/adr/0025-issuer-signed-http-identity.md).

| Configuration field | Value |
|---|---|
| `issuer` | Exact HTTPS issuer URL in the token's `iss` claim |
| `audience` | Dedicated resource identifier in the token's string `aud` claim |
| `jwks` | Object with a `keys` array of issuer-issued RSA public JWKs, each with a unique `kid` and a modulus of at least 2048 bits |
| `principal_claim` | Issuer-controlled string claim to map, defaulting to `sub` |
| `principals` | Exact claim-value-to-principal object, for example `{"sage-subject":"agent:sage"}` |
| `service_principals` | Optional, disjoint map of issuer subject values reserved for service clients, for example `{"ingest-subject":"system:ingest"}` |
| `revoked_jtis` | Optional array of revoked token IDs |

Use a claim whose values the issuer assigns and reserves for the lifetime of the
principal. In particular, keep service subjects exclusive to service clients.
Every `system:*` principal has trusted platform authority. Keep these mappings
exclusive to administrative clients and omit them from MCP. Configure their
issuer client-credentials access tokens with a lifetime of at most 300 seconds.

Send the credential as `Authorization: Bearer <access-token>`. The token
header uses `typ: at+jwt` (or `application/at+jwt`), `alg: RS256`, and the
trusted key's `kid`. Tokens carry `iss`, `aud`, `sub`, `exp`, `iat`, `jti`
and any configured mapping claim. All access tokens have a one-hour maximum lifetime. Use integer Unix timestamps and unique token IDs.
Provide the issuer configuration with the token type and exact audience before
enabling the service.

For delegated agent requests, have the issuer sign the target principal in
`memoramum_on_behalf_of` and the session identifier in `memoramum_session`.
Configure the exact actor/user pair in `MEMORAMUM_DELEGATIONS`. Supply the
same session in `X-Memoramum-Session` for MCP and for REST routes without
a flow body. For REST context blocks, use `flow.session_id` and ensure any
session header agrees. Optional actor and on-behalf-of assertions must match
the token. Service tokens omit delegation claims.

Fetch public JWKs through the issuer's trusted administrative channel and publish
them to all replicas. Publish an updated file by atomic replacement. For
Kubernetes projected volumes, mount the directory so file updates are visible
to the process. Publish both old and new keys before switching the issuer to
the new key, then remove the old key after its tokens expire. For compromised
keys, remove them immediately. To revoke individual tokens, add their `jti`
values to `revoked_jtis` through the same file update and retain those entries
through token expiration. Changes take effect when requests on each replica
read the updated file. Missing or invalid configuration rejects authentication,
including during a failed update.
