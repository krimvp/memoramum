-- Only additional restrictions are materialized. Membership is never cached.
-- The target scope stays on memories, the full audit graph on memory_derivations.
CREATE TABLE memory_source_scopes (
    memory_id uuid NOT NULL REFERENCES memories(id),
    scope_id text NOT NULL REFERENCES scopes(id),
    PRIMARY KEY (memory_id, scope_id)
);

-- Existing rows have flattened episode links. Reconstruct the conservative
-- union over ancestors, stopping at an explicit release. UNION also bounds
-- recursion on old data that contains a cycle. Ambiguous inherited links
-- remain restricted until reviewed (ADR-0024).
WITH RECURSIVE protected AS (
    SELECT m.id, m.scope_id, m.categories, p.activity
    FROM memories m LEFT JOIN memory_provenance p ON m.id=p.memory_id
    WHERE NOT (coalesce(p.activity, '{}'::jsonb) ?| ARRAY['promoted_from','promotion_policy_decision_id'])
), required(memory_id, scope_id) AS (
    SELECT d.memory_id, e.scope_id
    FROM memory_derivations d JOIN episodes e ON d.source_type='episode' AND e.id=d.source_id
    JOIN protected p ON p.id=d.memory_id
    WHERE NOT (e.source_kind='dev_observation' AND coalesce(p.activity->>'surface','')='ide'
               AND 'codebase_convention'=ANY(p.categories)
               AND (p.scope_id LIKE 'module:%' OR p.scope_id LIKE 'project/%'))
    UNION
    SELECT d.memory_id, m.scope_id
    FROM memory_derivations d JOIN memories m ON d.source_type='memory' AND m.id=d.source_id
    JOIN protected p ON p.id=d.memory_id
    UNION
    SELECT d.memory_id, r.scope_id
    FROM required r JOIN memory_derivations d ON d.source_type='memory' AND d.source_id=r.memory_id
    JOIN protected p ON p.id=d.memory_id
)
INSERT INTO memory_source_scopes (memory_id, scope_id)
SELECT r.memory_id, r.scope_id FROM required r JOIN memories m ON r.memory_id=m.id
WHERE r.scope_id <> m.scope_id;
