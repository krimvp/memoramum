# ADR-0030 — Serve modern and legacy MCP clients from one registry

**Status:** accepted · **Context docs:** [04](../04-agent-interface.md), [07](../07-operations.md)

## Decision

Use the official MCP Python SDK 2.x for stdio and Streamable HTTP. Support
the [2026-07-28 protocol](https://modelcontextprotocol.io/specification/2026-07-28)
alongside legacy initialization on the existing endpoint. Keep a single tool
registry. Expose schemas, titles and behavioral hints. Reject unknown arguments
before dispatch and inject the current request context through the SDK.

## Alternatives considered

Maintaining two endpoints splits authentication and the tool contract. A
flag-day cutover would strand agents that still send `initialize`.

## Why one registry wins here

Sage can migrate independently of Marge. Both still have the same audience,
delegation, policy and audit checks within a deployment. Discovery and tool
listing require the same credentials as tool calls. The client can cache the
static tool and prompt catalogs privately for a minute. Tool deliveries remain
per-call. Hints never grant access. Recall has delivery side effects on
access counts and recency, so it does not advertise read-only behavior.

## Costs accepted

The SDK's in-process Python return types change. The supported integration
boundary is the protocol. Compatibility tests launch both generations of
stdio clients and exercise HTTP routing. Keep subscriptions disabled until a
cross-replica delivery contract exists.
