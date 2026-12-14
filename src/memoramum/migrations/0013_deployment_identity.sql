-- Owned by the migration role. Development databases may remain unbound.
CREATE TABLE deployment_identity (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    org_scope_id text NOT NULL CHECK (length(btrim(org_scope_id)) > 0),
    bound_at timestamptz NOT NULL DEFAULT now()
);
