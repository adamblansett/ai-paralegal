"""Helm chart validation & template smoke test suite for deploy/helm/ai-paralegal."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.core.config import Settings, validate_production_security

REPO_ROOT = Path(__file__).resolve().parents[2]
HELM_CHART_DIR = REPO_ROOT / "deploy" / "helm" / "ai-paralegal"
TEMPLATES_DIR = HELM_CHART_DIR / "templates"


def _lookup_value(values: dict[str, Any], dotted_path: str) -> Any:
    current: Any = values
    for part in dotted_path.split("."):
        current = current[part]
    return current


def _render_helm_template_offline(
    template_text: str,
    values: dict[str, Any],
    *,
    release_name: str = "ai-paralegal",
    chart_version: str = "0.1.0",
) -> str:
    """Deterministically render chart templates using values.yaml for offline YAML validation."""
    fullname = "ai-paralegal"
    labels_yaml = (
        f"app.kubernetes.io/name: {fullname}\n"
        f"app.kubernetes.io/instance: {release_name}\n"
        f'app.kubernetes.io/version: "{chart_version}"\n'
        "app.kubernetes.io/managed-by: Helm"
    )
    secret_name = str(values.get("secrets", {}).get("existingSecret") or f"{fullname}-secrets")

    # Strip Helm conditional control tags & fail guard lines for default-enabled rendering
    lines: list[str] = []
    skip_depth = 0
    for raw_line in template_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("{{- if ") or stripped.startswith("{{ if "):
            if "enforceNonDefault" in stripped or "serviceMonitor.enabled" in stripped:
                skip_depth += 1
            continue
        if stripped in {"{{- end }}", "{{ end }}", "{{- else }}", "{{ else }}"}:
            if skip_depth > 0 and "end" in stripped:
                skip_depth -= 1
            continue
        if skip_depth > 0:
            continue
        lines.append(raw_line)
    text = "\n".join(lines)

    # Expand `{{- include "ai-paralegal.labels" . | nindent N }}`
    def _replace_labels(match: re.Match[str]) -> str:
        indent = " " * int(match.group(1))
        return "\n".join(f"{indent}{line}" for line in labels_yaml.splitlines())

    text = re.sub(
        r'^[ \t]*\{\{-?\s*include\s+"ai-paralegal\.labels"\s+\.\s*\|\s*nindent\s+(\d+)\s*-?\}\}',
        _replace_labels,
        text,
        flags=re.MULTILINE,
    )

    # Expand `{{- toYaml .Values.foo.bar | nindent N }}`
    def _replace_to_yaml(match: re.Match[str]) -> str:
        dotted = match.group(1)
        indent = " " * int(match.group(2))
        val = _lookup_value(values, dotted)
        dumped = yaml.safe_dump(val, sort_keys=False).rstrip("\n")
        return "\n".join(f"{indent}{line}" for line in dumped.splitlines())

    text = re.sub(
        r"^[ \t]*\{\{-?\s*toYaml\s+\.Values\.([A-Za-z0-9_.]+)\s*\|\s*nindent\s+(\d+)\s*-?\}\}",
        _replace_to_yaml,
        text,
        flags=re.MULTILINE,
    )

    # Expand inline helpers
    text = re.sub(
        r'\{\{-?\s*include\s+"ai-paralegal\.fullname"\s+\.\s*-?\}\}',
        fullname,
        text,
    )
    text = re.sub(
        r'\{\{-?\s*include\s+"ai-paralegal\.secretName"\s+\.\s*-?\}\}',
        secret_name,
        text,
    )

    # Expand `{{ .Values.foo.bar | quote }}`
    def _replace_quoted(match: re.Match[str]) -> str:
        val = str(_lookup_value(values, match.group(1)))
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    text = re.sub(
        r"\{\{-?\s*\.Values\.([A-Za-z0-9_.]+)\s*\|\s*quote\s*-?\}\}",
        _replace_quoted,
        text,
    )

    # Expand plain `{{ .Values.foo.bar }}`
    def _replace_plain(match: re.Match[str]) -> str:
        return str(_lookup_value(values, match.group(1)))

    text = re.sub(
        r"\{\{-?\s*\.Values\.([A-Za-z0-9_.]+)\s*-?\}\}",
        _replace_plain,
        text,
    )
    return text


def _assert_hardened_pod_spec(pod_spec: dict[str, Any], label: str) -> None:
    """Assert required non-root, read-only rootfs, drop ALL capabilities, and resource bounds."""
    pod_sc = pod_spec.get("securityContext") or {}
    assert pod_sc.get("runAsNonRoot") is True, f"{label}: pod must set runAsNonRoot=true"
    assert int(pod_sc.get("runAsUser", 0)) > 0, f"{label}: pod must set non-zero runAsUser"

    containers = pod_spec.get("containers") or []
    assert len(containers) >= 1, f"{label}: must declare at least one container"
    for container in containers:
        cname = container.get("name", "<unnamed>")
        csc = container.get("securityContext") or {}
        assert csc.get("readOnlyRootFilesystem") is True, (
            f"{label}/{cname}: container must set readOnlyRootFilesystem=true"
        )
        assert csc.get("allowPrivilegeEscalation") is False, (
            f"{label}/{cname}: container must set allowPrivilegeEscalation=false"
        )
        dropped = (csc.get("capabilities") or {}).get("drop") or []
        assert "ALL" in dropped, f"{label}/{cname}: container must drop ALL capabilities"

        resources = container.get("resources") or {}
        assert "requests" in resources and "limits" in resources, (
            f"{label}/{cname}: container must define resources.requests and resources.limits"
        )


def test_helm_chart_and_values_metadata_valid() -> None:
    """Chart.yaml and values.yaml parse cleanly and enforce secure production defaults."""
    chart = yaml.safe_load((HELM_CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    values = yaml.safe_load((HELM_CHART_DIR / "values.yaml").read_text(encoding="utf-8"))

    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "ai-paralegal"
    assert chart["type"] == "application"
    assert re.match(r"^\d+\.\d+\.\d+", str(chart["version"]))
    assert re.match(r"^\d+\.\d+\.\d+", str(chart["appVersion"]))

    # Security-first default configuration values
    cfg = values["config"]
    assert cfg["appEnv"] == "production"
    assert str(cfg["authAutoSeedDemoUsers"]).lower() == "false"
    assert str(cfg["llmRedactPiiForCloud"]).lower() == "true"
    assert str(cfg["llmBlockPrivilegedForCloud"]).lower() == "true"
    assert cfg["s3ServerSideEncryption"] == "aws:kms"

    # High-availability & network isolation enabled by default
    assert values["api"]["replicaCount"] >= 2
    assert values["api"]["autoscaling"]["enabled"] is True
    assert values["api"]["pdb"]["enabled"] is True
    assert values["networkPolicy"]["enabled"] is True
    assert values["beat"]["enabled"] is True
    assert values["smokeTest"]["enabled"] is True

    # Secrets block must expose existingSecret and enforceNonDefault guard
    secrets = values["secrets"]
    assert "existingSecret" in secrets
    assert "enforceNonDefault" in secrets
    assert "CHANGE_ME" in secrets["databaseUrl"]
    assert "REPLACE_WITH" in secrets["authSecretKey"]
    assert secrets["geminiApiKey"] == ""


def test_helm_templates_yaml_syntax_security_context_and_probes() -> None:
    """All Helm templates render to valid YAML with hardened securityContext and health probes."""
    values = yaml.safe_load((HELM_CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    chart = yaml.safe_load((HELM_CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))

    required_templates = [
        TEMPLATES_DIR / "configmap.yaml",
        TEMPLATES_DIR / "secret.yaml",
        TEMPLATES_DIR / "api-deployment.yaml",
        TEMPLATES_DIR / "worker-deployment.yaml",
        TEMPLATES_DIR / "frontend-deployment.yaml",
        TEMPLATES_DIR / "ingress.yaml",
        TEMPLATES_DIR / "networkpolicy.yaml",
        TEMPLATES_DIR / "tests" / "test-connection.yaml",
    ]

    rendered_docs: list[dict[str, Any]] = []
    for tpl_path in required_templates:
        assert tpl_path.is_file(), f"Missing Helm template: {tpl_path}"
        rendered = _render_helm_template_offline(
            tpl_path.read_text(encoding="utf-8"),
            values,
            chart_version=str(chart["appVersion"]),
        )
        docs = [d for d in yaml.safe_load_all(rendered) if d is not None]
        assert len(docs) >= 1, f"Template {tpl_path.name} rendered zero YAML documents"
        rendered_docs.extend(docs)

    deployments: dict[str, dict[str, Any]] = {}
    smoke_pods: list[dict[str, Any]] = []
    kinds_found: set[str] = set()

    for doc in rendered_docs:
        kind = str(doc["kind"])
        kinds_found.add(kind)
        name = str(doc["metadata"]["name"])
        if kind == "Deployment":
            deployments[name] = doc
            _assert_hardened_pod_spec(doc["spec"]["template"]["spec"], f"Deployment/{name}")
        elif kind == "Pod":
            smoke_pods.append(doc)
            _assert_hardened_pod_spec(doc["spec"], f"Pod/{name}")

    assert {
        "ConfigMap",
        "Secret",
        "Deployment",
        "Service",
        "HorizontalPodAutoscaler",
        "PodDisruptionBudget",
        "Ingress",
        "NetworkPolicy",
        "Pod",
    }.issubset(kinds_found)

    # Verify API liveness and readiness probes
    api_dep = deployments["ai-paralegal-api"]
    api_container = api_dep["spec"]["template"]["spec"]["containers"][0]
    assert api_container["livenessProbe"]["httpGet"]["path"] == "/api/v1/health/live"
    assert api_container["readinessProbe"]["httpGet"]["path"] == "/api/v1/health/ready"

    # Verify Frontend liveness and readiness probes
    fe_dep = deployments["ai-paralegal-frontend"]
    fe_container = fe_dep["spec"]["template"]["spec"]["containers"][0]
    assert fe_container["livenessProbe"]["httpGet"]["path"] == "/"
    assert fe_container["readinessProbe"]["httpGet"]["path"] == "/"

    # Verify worker & beat deployments are present and hardened
    assert "ai-paralegal-worker" in deployments
    assert "ai-paralegal-beat" in deployments

    # Verify Helm test hook Pod manifest
    assert len(smoke_pods) == 1
    test_pod = smoke_pods[0]
    annotations = test_pod["metadata"].get("annotations") or {}
    assert annotations.get("helm.sh/hook") == "test"
    assert "hook-succeeded" in str(annotations.get("helm.sh/hook-delete-policy", ""))
    assert test_pod["spec"]["restartPolicy"] == "Never"
    cmd_blob = " ".join(test_pod["spec"]["containers"][0]["command"])
    assert "/api/v1/health/live" in cmd_blob
    assert "/api/v1/health/ready" in cmd_blob
    assert "http://frontend:" in cmd_blob


def test_helm_non_default_secret_validation_and_runtime_guard() -> None:
    """Secret template enforces non-default guards and runtime startup rejects weak secrets."""
    secret_tpl = (TEMPLATES_DIR / "secret.yaml").read_text(encoding="utf-8")
    assert "existingSecret" in secret_tpl
    assert "enforceNonDefault" in secret_tpl
    assert "CHANGE_ME" in secret_tpl
    assert "REPLACE_WITH" in secret_tpl
    assert "fail " in secret_tpl

    # Runtime backend fail-fast check rejects default/short production secrets
    with pytest.raises(RuntimeError, match="AUTH_SECRET_KEY"):
        validate_production_security(
            Settings(
                app_env="production",
                auth_secret_key="short-secret",
                auth_auto_seed_demo_users=False,
                cors_origins="https://paralegal.example.com",
            )
        )

    with pytest.raises(RuntimeError, match="AUTH_AUTO_SEED_DEMO_USERS"):
        validate_production_security(
            Settings(
                app_env="production",
                auth_secret_key="a" * 64,
                auth_auto_seed_demo_users=True,
                cors_origins="https://paralegal.example.com",
            )
        )

    # Strong non-default production settings pass cleanly
    validate_production_security(
        Settings(
            app_env="production",
            auth_secret_key="x" * 64,
            auth_auto_seed_demo_users=False,
            cors_origins="https://paralegal.example.com",
        )
    )


def test_helm_cli_lint_template_and_secret_guard_if_installed() -> None:
    """Execute real `helm lint` and `helm template` checks whenever helm is on PATH."""
    helm_bin = shutil.which("helm")
    if helm_bin is None:
        pytest.skip("helm CLI not installed in this environment")

    lint = subprocess.run(
        [helm_bin, "lint", str(HELM_CHART_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert lint.returncode == 0, f"helm lint failed:\n{lint.stdout}\n{lint.stderr}"

    rendered = subprocess.run(
        [helm_bin, "template", "ai-paralegal", str(HELM_CHART_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rendered.returncode == 0, f"helm template failed:\n{rendered.stderr}"
    docs = [d for d in yaml.safe_load_all(rendered.stdout) if d is not None]
    assert len(docs) >= 10

    for doc in docs:
        if doc["kind"] == "Deployment":
            _assert_hardened_pod_spec(
                doc["spec"]["template"]["spec"],
                f"HelmRendered/Deployment/{doc['metadata']['name']}",
            )
        elif doc["kind"] == "Pod":
            _assert_hardened_pod_spec(
                doc["spec"],
                f"HelmRendered/Pod/{doc['metadata']['name']}",
            )

    # Verify existingSecret omits chart-managed Secret
    ext_secret = subprocess.run(
        [
            helm_bin,
            "template",
            "ai-paralegal",
            str(HELM_CHART_DIR),
            "--set",
            "secrets.existingSecret=kms-managed-secrets",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    ext_docs = [d for d in yaml.safe_load_all(ext_secret.stdout) if d is not None]
    assert not any(d["kind"] == "Secret" for d in ext_docs)

    # Verify enforceNonDefault=true rejects default placeholder secrets
    rejected = subprocess.run(
        [
            helm_bin,
            "template",
            "ai-paralegal",
            str(HELM_CHART_DIR),
            "--set",
            "secrets.enforceNonDefault=true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode != 0
    assert "override default placeholders" in rejected.stderr

    # Verify enforceNonDefault=true succeeds with non-default strong secrets
    accepted = subprocess.run(
        [
            helm_bin,
            "template",
            "ai-paralegal",
            str(HELM_CHART_DIR),
            "--set",
            "secrets.enforceNonDefault=true",
            "--set",
            "secrets.databaseUrl=postgresql+asyncpg://prod:Sup3rStr0ng!@pg.internal:5432/prod",
            "--set",
            f"secrets.authSecretKey={'s' * 64}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert accepted.returncode == 0, accepted.stderr
