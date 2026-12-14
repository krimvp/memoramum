"""Check the chart topology and credential isolation in rendered manifests."""

import sys
from pathlib import Path

import yaml


def read_manifests(path):
    docs = [doc for doc in yaml.safe_load_all(Path(path).read_text()) if doc]
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}


def pod_spec(object_):
    return object_["spec"]["template"]["spec"]


def projected_names(spec):
    credentials = next(volume for volume in spec["volumes"] if volume["name"] == "credentials")
    assert credentials["projected"]["defaultMode"] == 0o440
    return {source["secret"]["name"] for source in credentials["projected"]["sources"]}


def main():
    default, enabled = map(read_manifests, sys.argv[1:])
    assert {kind for kind, _ in default} == {"ConfigMap", "Deployment", "Job", "Service"}
    assert len(default) == 7
    assert len(enabled) == 9
    migration = default["Job", "smoke-migrate"]
    assert migration["metadata"]["annotations"]["helm.sh/hook"] == "pre-install,pre-upgrade"
    assert projected_names(pod_spec(migration)) == {"schema-db", "postgres-ca"}
    script = default["ConfigMap", "smoke-sql"]["data"]["migrate.py"]
    compile(script, "migration hook", "exec")

    for name, auth_files in (
        ("api", {"rest-tokens"}),
        ("mcp", {"mcp-oidc"}),
        ("worker", {"model-provider"}),
    ):
        spec = pod_spec(default["Deployment", f"smoke-{name}"])
        container = spec["containers"][0]
        assert projected_names(spec) == {"runtime-db", "attestations", "postgres-ca"} | auth_files
        assert spec["automountServiceAccountToken"] is False
        assert spec["securityContext"]["runAsNonRoot"] is True
        assert container["securityContext"]["readOnlyRootFilesystem"] is True
        assert container["command"] == [f"memoramum-{name}"]
        assert container["image"].startswith("registry.example.com/memoramum@sha256:")
        if name != "worker":
            service = default["Service", f"smoke-{name}"]
            assert service["spec"]["type"] == "ClusterIP"
            assert container["livenessProbe"]["httpGet"]["path"] == "/livez"
            assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
        else:
            assert "ports" not in container
            assert spec["terminationGracePeriodSeconds"] >= 60
            assert "exec" in container["readinessProbe"]

    assert enabled["Deployment", "smoke-api"]["spec"]["replicas"] == 3
    assert enabled["Deployment", "smoke-worker"]["spec"]["replicas"] == 0
    assert enabled["Ingress", "smoke"]["spec"]["tls"][0]["secretName"] == "public-tls"
    policy = enabled["NetworkPolicy", "smoke"]["spec"]
    assert set(policy["policyTypes"]) == {"Ingress", "Egress"}
    assert policy["egress"][0]["ports"] == [{"protocol": "TCP", "port": 5432}]


if __name__ == "__main__":
    main()
