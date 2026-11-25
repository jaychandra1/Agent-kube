import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

import activity
import cards
import runtime
import tools
from conftest import NOW, container, make_pod

T0 = datetime(2026, 11, 25, 6, 12, 0, tzinfo=timezone.utc).timestamp()   # tests run with TIMEZONE=UTC
PARSE = activity.parse_admission


def review(op, resource, sub="", kind="", user="alice@corp", ns="payments", name="api", obj=None, old=None,
           dry=False, group="", uid="u-1", extra=None):
    return {"apiVersion": "admission.k8s.io/v1", "kind": "AdmissionReview", "request": {
        "uid": uid, "operation": op, "resource": {"group": group, "version": "v1", "resource": resource},
        "subResource": sub, "kind": {"kind": kind}, "namespace": ns, "name": name,
        "userInfo": {"username": user, "groups": ["system:authenticated"], "extra": extra or {}},
        "object": obj, "oldObject": old, "dryRun": dry}}


def deploy(images, replicas=2, env=None, resources=None, restarted_at=None, pod=None, **spec):
    containers = [{"name": n, "image": i} for n, i in images.items()]
    if env is not None:
        containers[0]["env"] = [{"name": k, "value": v} for k, v in env.items()]
    if resources is not None:
        containers[0]["resources"] = resources
    template = {"spec": {"containers": containers, **(pod or {})}}
    if restarted_at:
        template["metadata"] = {"annotations": {"kubectl.kubernetes.io/restartedAt": restarted_at}}
    return {"metadata": {"name": "api"}, "spec": {"replicas": replicas, "template": template, **spec}}


def update(resource, kind, old, new, **kw):
    return PARSE(review("UPDATE", resource, kind=kind, old=old, obj=new, **kw))


def restart(**kw):
    return update("deployments", "Deployment", deploy({"app": "api:1"}),
                  deploy({"app": "api:1"}, restarted_at="2026-11-25T06:12:00Z"), group="apps", **kw)


def at(event, clock):
    """The same event, recorded at 06:12:<ss> or the given HH:MM:SS on 2026-11-25 (UTC)."""
    return dict(event, time=f"2026-11-25T{clock}+00:00")


# --- exec and other access ---

def test_exec_is_reported_with_user_container_and_command():
    e = PARSE(review("CONNECT", "pods", "exec", "PodExecOptions",
                     obj={"kind": "PodExecOptions", "container": "app", "command": ["sh", "-c", "id"]}))
    assert e["category"] == "access" and e["action"] == "exec" and e["severity"] == "warning"
    assert activity.describe(e) == "alice@corp exec into Pod api in namespace payments (container app): `sh -c id`"


def test_port_forward_and_attach():
    pf = PARSE(review("CONNECT", "pods", "portforward", obj={"ports": [8080, 9090]}))
    assert pf["action"] == "port-forward" and "ports 8080,9090" in activity.describe(pf)
    assert PARSE(review("CONNECT", "pods", "attach", obj={"container": "app"}))["action"] == "attach"


def test_debug_container():
    old = {"spec": {"ephemeralContainers": [{"name": "debugger-a", "image": "busybox"}]}}
    new = {"spec": {"ephemeralContainers": [{"name": "debugger-a", "image": "busybox"},
                                            {"name": "debugger-b", "image": "nicolaka/netshoot", "command": ["sh"]}]}}
    e = PARSE(review("UPDATE", "pods", "ephemeralcontainers", "Pod", old=old, obj=new))
    assert e["category"] == "access"
    assert activity.describe(e) == \
        "alice@corp started a debug container in Pod api in namespace payments (debugger-b, nicolaka/netshoot): `sh`"


def test_iam_session_tells_people_on_a_shared_role_apart():
    extra = {"sessionName": ["ravi@corp"], "arn": ["arn:aws:sts::123456789012:assumed-role/Admin/ravi@corp"]}
    e = PARSE(review("DELETE", "pods", kind="Pod", user="admin-role", extra=extra))
    assert activity.describe(e) == "admin-role (ravi@corp) deleted Pod api in namespace payments"
    assert "123456789012" not in json.dumps(e)  # the account id and ARN are not kept
    own = PARSE(review("DELETE", "pods", kind="Pod", user="ravi@corp", extra=extra))
    assert activity.describe(own).startswith("ravi@corp deleted Pod")


@pytest.mark.parametrize("user,session,shown", [
    # EKS access entries name people by ARN: show the person and the role, never the account id
    ("arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_AdministratorAccess_597c34e96be3f09a/jaya.devops-corp.io",
     "jaya.devops@corp.io", "jaya.devops@corp.io (AdministratorAccess)"),
    ("arn:aws:sts::123456789012:assumed-role/ci-deploy/GitHubActions", "", "GitHubActions (ci-deploy)"),
    ("arn:aws:iam::123456789012:user/team/ravi", "", "ravi (IAM user)"),
    ("system:serviceaccount:trivy-system:trivy-operator", "", "trivy-system/trivy-operator (service account)"),
    ("kubernetes-admin", "", "kubernetes-admin"),
])
def test_callers_are_shown_the_way_people_know_them(user, session, shown):
    e = PARSE(review("DELETE", "pods", kind="Pod", user=user, extra={"sessionName": [session]} if session else None))
    assert activity.who(e) == shown and e["user"] == user   # the event keeps the full name
    assert activity.describe(e) == f"{shown} deleted Pod api in namespace payments"
    assert activity.headline(e) == "Deleted Pod api" and activity.byline(e) == f"{shown} · namespace payments"


# --- created / deleted, filters ---

def test_created_service_takes_name_from_object():
    e = PARSE(review("CREATE", "services", kind="Service", name="", obj={"metadata": {"name": "api-public"}}))
    assert e["category"] == "api" and e["severity"] == "info"
    assert activity.describe(e) == "alice@corp created Service api-public in namespace payments"


def test_deleted_secret_keeps_only_the_name():
    e = PARSE(review("DELETE", "secrets", kind="Secret", name="db-pass",
                     old={"metadata": {"name": "db-pass"}, "data": {"password": "c2VjcmV0"}}))
    assert e["category"] == "config" and e["name"] == "db-pass" and e["severity"] == "warning"
    assert "c2VjcmV0" not in json.dumps(e) and "data" not in e


@pytest.mark.parametrize("user", ["system:serviceaccount:kube-system:deployment-controller", "system:node:ip-10-0-1-1",
                                  "system:kube-scheduler", "eks:addon-manager", "system:serviceaccount:kubesupport:x"])
def test_kubernetes_own_components_are_ignored(user):
    assert PARSE(review("CREATE", "services", kind="Service", user=user)) is None


def test_ci_service_accounts_are_reported():
    e = PARSE(review("CREATE", "deployments", kind="Deployment", user="system:serviceaccount:ci:deployer", group="apps"))
    assert e and e["user"] == "system:serviceaccount:ci:deployer"


def test_dry_run_and_ignored_namespace():
    assert PARSE(review("CREATE", "services", kind="Service", dry=True)) is None
    assert PARSE(review("CREATE", "services", kind="Service", ns="kube-node-lease")) is None


def test_ignored_kinds(monkeypatch):
    monkeypatch.setattr(activity, "IGNORE_KINDS", {"pod", "job"})
    assert PARSE(review("DELETE", "pods", kind="Pod")) is None
    assert PARSE(review("CREATE", "jobs", kind="Job", group="batch")) is None
    assert PARSE(review("CONNECT", "pods", "exec", obj={"command": ["sh"]})) is None
    assert PARSE(review("CREATE", "services", kind="Service"))


# --- restarts and workload changes ---

def test_rollout_restart():
    e = restart()
    assert e["category"] == "workload" and e["action"] == "restarted" and e["severity"] == "warning"
    assert activity.describe(e) == "alice@corp restarted Deployment api in namespace payments (rollout restart)"
    # a later update that still carries the same stamp is not another restart
    same = deploy({"app": "api:1"}, restarted_at="2026-11-25T06:12:00Z")
    assert update("deployments", "Deployment", same, same, group="apps") is None
    again = update("statefulsets", "StatefulSet", same, deploy({"app": "api:1"}, restarted_at="2026-11-25T07:00:00Z"),
                   group="apps")
    assert again["action"] == "restarted" and again["kind"] == "StatefulSet"


def test_image_change_is_reported_but_noop_update_is_not():
    changed = update("deployments", "Deployment", deploy({"app": "api:1.2"}), deploy({"app": "api:1.3"}), group="apps")
    assert changed["category"] == "workload" and changed["detail"] == "image app: api:1.2 → api:1.3"
    assert activity.describe(changed) == \
        "alice@corp updated Deployment api in namespace payments (image app: api:1.2 → api:1.3)"
    assert update("deployments", "Deployment", deploy({"app": "api:1.2"}), deploy({"app": "api:1.2"}), group="apps") is None


def test_restart_together_with_an_image_change():
    e = update("deployments", "Deployment", deploy({"app": "api:1.2"}),
               deploy({"app": "api:1.3"}, restarted_at="2026-11-25T06:12:00Z"), group="apps")
    assert e["action"] == "updated" and e["detail"] == "rollout restart; image app: api:1.2 → api:1.3"


def test_env_change_names_variables_not_values():
    old = deploy({"app": "api:1"}, env={"DB_PASSWORD": "old-secret", "LOG_LEVEL": "info"})
    new = deploy({"app": "api:1"}, env={"DB_PASSWORD": "new-secret", "LOG_LEVEL": "info", "FEATURE_X": "on"})
    e = update("deployments", "Deployment", old, new, group="apps")
    assert e["detail"] == "env app: DB_PASSWORD, FEATURE_X"
    assert "secret" not in json.dumps(e)


def test_resources_pause_and_strategy():
    old = deploy({"app": "api:1"}, resources={"limits": {"memory": "256Mi"}})
    new = deploy({"app": "api:1"}, resources={"limits": {"memory": "512Mi"}, "requests": {"cpu": "100m"}},
                 paused=True, strategy={"type": "Recreate"})
    detail = update("deployments", "Deployment", old, new, group="apps")["detail"]
    assert "resources app: cpu request - → 100m, memory limit 256Mi → 512Mi" in detail
    assert "rollout paused" in detail and "strategy changed" in detail
    resumed = update("deployments", "Deployment", new, deploy({"app": "api:1"}, resources=new["spec"]["template"]["spec"]
                     ["containers"][0]["resources"], strategy={"type": "Recreate"}), group="apps")
    assert resumed["detail"] == "rollout resumed"


def test_pod_template_and_container_changes():
    old = deploy({"app": "api:1", "sidecar": "envoy:1"}, pod={"serviceAccountName": "default"})
    new = deploy({"app": "api:1"}, pod={"serviceAccountName": "api", "volumes": [{"name": "tmp"}]})
    new["spec"]["template"]["spec"]["containers"][0]["args"] = ["--verbose"]
    detail = update("daemonsets", "DaemonSet", old, new, group="apps")["detail"]
    assert "app: args changed" in detail and "container sidecar removed" in detail
    assert "pod spec: serviceAccountName, volumes changed" in detail


def test_workload_update_that_changes_nothing_real_is_dropped():
    old = deploy({"app": "api:1"})
    new = deploy({"app": "api:1"})
    new["metadata"]["annotations"] = {"deployment.kubernetes.io/revision": "7"}
    new["status"] = {"readyReplicas": 2}
    assert update("deployments", "Deployment", old, new, group="apps") is None


def test_scaling_through_the_scale_subresource():
    e = PARSE(review("UPDATE", "deployments", "scale", "Scale", group="apps",
                     old={"spec": {"replicas": 2}}, obj={"spec": {"replicas": 5}}))
    assert e["action"] == "scaled" and e["kind"] == "Deployment" and e["category"] == "workload"
    assert activity.describe(e) == "alice@corp scaled Deployment api in namespace payments (2 → 5)"


def test_helm_release():
    release = {"metadata": {"name": "sh.helm.release.v1.api.v12", "labels": {"owner": "helm", "status": "deployed"}}}
    e = PARSE(review("CREATE", "secrets", kind="Secret", name="sh.helm.release.v1.api.v12", obj=release))
    assert e["category"] == "workload" and e["severity"] == "warning"
    assert activity.describe(e) == "alice@corp deployed Helm release api in namespace payments (revision 12)"
    # helm relabels and prunes its own history, that is not worth a line
    superseded = {"metadata": {"name": "sh.helm.release.v1.api.v11", "labels": {"owner": "helm", "status": "superseded"}}}
    assert update("secrets", "Secret", release, superseded, name="sh.helm.release.v1.api.v11") is None
    assert PARSE(review("DELETE", "secrets", kind="Secret", name="sh.helm.release.v1.api.v2")) is None


def test_cronjob_change_and_manual_job():
    e = update("cronjobs", "CronJob", {"spec": {"schedule": "0 2 * * *"}}, {"spec": {"schedule": "0 3 * * *"}},
               group="batch", name="nightly")
    assert e["category"] == "workload"
    assert activity.describe(e) == "alice@corp changed CronJob nightly in namespace payments (spec.schedule)"
    job = PARSE(review("CREATE", "jobs", kind="Job", group="batch", name="nightly-manual"))
    assert job["category"] == "workload" and job["action"] == "created" and job["severity"] == "info"


def test_pods_deleted_or_started_by_hand():
    e = PARSE(review("DELETE", "pods", kind="Pod", name="api-7d9f8b-x"))
    assert e["category"] == "workload"
    assert activity.describe(e) == "alice@corp deleted Pod api-7d9f8b-x in namespace payments"
    pod = {"metadata": {"generateName": "debug-"}, "spec": {"containers": [{"name": "c", "image": "busybox:1.36"}]}}
    made = PARSE(review("CREATE", "pods", kind="Pod", name="", obj=pod))
    assert activity.describe(made) == "alice@corp created Pod debug-* in namespace payments (busybox:1.36)"


# --- configuration ---

def test_configmap_change_lists_keys_not_values():
    old = {"metadata": {"name": "api-config"}, "data": {"LOG_LEVEL": "info", "DB_URL": "postgres://u:hunter2@db"}}
    new = {"metadata": {"name": "api-config"}, "data": {"LOG_LEVEL": "debug", "DB_URL": "postgres://u:hunter3@db", "NEW": "1"}}
    e = update("configmaps", "ConfigMap", old, new, name="api-config")
    assert e["category"] == "config"
    assert activity.describe(e) == \
        "alice@corp changed ConfigMap api-config in namespace payments (keys: DB_URL, LOG_LEVEL, NEW)"
    assert "hunter" not in json.dumps(e)


def test_secret_change_keeps_neither_key_names_nor_values():
    old = {"metadata": {"name": "db"}, "type": "Opaque", "data": {"password": "b2xk", "user": "YQ=="}}
    new = {"metadata": {"name": "db"}, "type": "Opaque", "data": {"password": "bmV3", "user": "YQ==", "host": "ZGI="}}
    e = update("secrets", "Secret", old, new, name="db")
    assert e["category"] == "config"
    assert activity.describe(e) == "alice@corp changed Secret db in namespace payments (2 key(s) changed)"
    text = json.dumps(e)
    assert "password" not in text and "host" not in text and "bmV3" not in text


def test_update_without_a_visible_change_is_dropped():
    noise = "kubectl.kubernetes.io/last-applied-configuration"
    old = {"metadata": {"name": "c", "resourceVersion": "1", "managedFields": [1], "annotations": {noise: "{a}"}},
           "data": {"A": "1"}}
    new = {"metadata": {"name": "c", "resourceVersion": "2", "managedFields": [2], "annotations": {noise: "{b}"}},
           "data": {"A": "1"}, "status": {"x": 1}}
    assert update("configmaps", "ConfigMap", old, new) is None


def test_namespace_label_change():
    label = "pod-security.kubernetes.io/enforce"
    e = update("namespaces", "Namespace", {"metadata": {"labels": {label: "restricted"}}},
               {"metadata": {"labels": {label: "privileged"}}}, ns="", name="uat")
    assert e["category"] == "config" and activity.describe(e) == f"alice@corp changed Namespace uat (labels: {label})"


# --- security, administration, everything else ---

def test_rbac_change_is_a_security_event():
    e = PARSE(review("UPDATE", "clusterrolebindings", kind="ClusterRoleBinding", ns="", name="temp-admin",
                     group="rbac.authorization.k8s.io"))
    assert e["category"] == "security" and e["severity"] == "critical"
    assert activity.describe(e) == "alice@corp changed ClusterRoleBinding temp-admin"


def test_node_cordon_drain_and_taints():
    ready, cordoned = {"spec": {}}, {"spec": {"unschedulable": True}}
    e = update("nodes", "Node", ready, cordoned, ns="", name="ip-10-0-1-1")
    assert e["category"] == "admin" and activity.describe(e) == "alice@corp cordoned Node ip-10-0-1-1"
    assert activity.describe(update("nodes", "Node", cordoned, ready, ns="", name="ip-10-0-1-1")) == \
        "alice@corp uncordoned Node ip-10-0-1-1"
    tainted = {"spec": {"taints": [{"key": "dedicated", "effect": "NoSchedule"}]}}
    assert activity.describe(update("nodes", "Node", ready, tainted, ns="", name="ip-10-0-1-1")) == \
        "alice@corp changed Node ip-10-0-1-1 (spec.taints)"
    drained = PARSE(review("CREATE", "pods", "eviction", "Eviction", name="api-7d9f8b-x", obj={"kind": "Eviction"}))
    assert drained["category"] == "admin" and drained["kind"] == "Pod"
    # "requested": a PodDisruptionBudget can still refuse it after we saw the request
    assert activity.describe(drained) == "alice@corp requested eviction of Pod api-7d9f8b-x in namespace payments"


def test_service_and_ingress_changes_name_the_fields():
    old = {"metadata": {"name": "api"}, "spec": {"type": "ClusterIP", "ports": [{"port": 80}]}}
    new = {"metadata": {"name": "api"}, "spec": {"type": "LoadBalancer", "ports": [{"port": 80}]}}
    e = update("services", "Service", old, new)
    assert e["category"] == "api" and e["severity"] == "warning"
    assert activity.describe(e) == "alice@corp changed Service api in namespace payments (spec.type)"
    scheme = "alb.ingress.kubernetes.io/scheme"
    ing = update("ingresses", "Ingress", {"metadata": {"annotations": {scheme: "internal"}}, "spec": {}},
                 {"metadata": {"annotations": {scheme: "internet-facing"}}, "spec": {}}, group="networking.k8s.io")
    assert activity.describe(ing) == f"alice@corp changed Ingress api in namespace payments (annotations: {scheme})"


@pytest.mark.parametrize("resource,kind,category", [
    ("networkpolicies", "NetworkPolicy", "admin"), ("storageclasses", "StorageClass", "admin"),
    ("serviceaccounts", "ServiceAccount", "security"), ("roles", "Role", "security"),
    ("resourcequotas", "ResourceQuota", "config"), ("horizontalpodautoscalers", "HorizontalPodAutoscaler", "api"),
    ("persistentvolumeclaims", "PersistentVolumeClaim", "api"), ("applications", "Application", "api"),
])
def test_any_other_kind_lands_in_a_section(resource, kind, category):
    created = PARSE(review("CREATE", resource, kind=kind))
    assert created["category"] == category
    assert activity.describe(created) == f"alice@corp created {kind} api in namespace payments"
    changed = update(resource, kind, {"spec": {"a": 1}}, {"spec": {"a": 2}})
    assert changed["category"] == category
    assert activity.describe(changed) == f"alice@corp changed {kind} api in namespace payments (spec.a)"


@pytest.mark.parametrize("op,resource,severity", [
    ("CREATE", "clusterrolebindings", "critical"), ("DELETE", "clusterrolebindings", "critical"),
    ("UPDATE", "clusterroles", "warning"), ("CREATE", "roles", "warning"),
    ("CREATE", "securitycontextconstraints", "critical"), ("UPDATE", "customresourcedefinitions", "critical"),
    ("CREATE", "storageclasses", "critical"),
    ("DELETE", "namespaces", "critical"), ("CREATE", "namespaces", "info"), ("DELETE", "nodes", "critical"),
    ("CREATE", "secrets", "warning"), ("CREATE", "configmaps", "info"), ("DELETE", "configmaps", "warning"),
    ("CREATE", "deployments", "warning"), ("DELETE", "deployments", "warning"), ("CREATE", "jobs", "info"),
    ("CREATE", "services", "info"), ("DELETE", "services", "warning"), ("CREATE", "networkpolicies", "warning"),
])
def test_severity(op, resource, severity):
    assert PARSE(review(op, resource, kind="X"))["severity"] == severity


def test_cluster_admin_in_a_namespace_is_critical():
    bind = lambda role: PARSE(review("CREATE", "rolebindings", kind="RoleBinding",   # noqa: E731
                                     obj={"metadata": {"name": "b"}, "roleRef": {"kind": "ClusterRole", "name": role}}))
    assert bind("cluster-admin")["severity"] == "critical" and bind("view")["severity"] == "warning"


# --- the card ---

@pytest.fixture
def feed(monkeypatch):
    sent, now = [], {"t": T0}
    f = activity.ActivityFeed(batch_seconds=60, notify=sent.append, clock=lambda: now["t"])
    monkeypatch.setattr(activity, "FEED", f)

    def flush(after=60):
        now["t"] += after
        return f.flush()
    f.flush_after = flush
    return f, sent


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def texts(card) -> list[str]:
    return [n["text"] for n in walk(card["body"]) if n.get("type") == "TextBlock" and n["text"] != "●"]


def icons(card) -> list[str]:
    return [n["name"] for n in walk(card["body"]) if n.get("type") == "Icon"]


def rows(card) -> list[tuple]:
    """(what happened, the line under it, severity) for every action row on the card."""
    look = {"ErrorCircle": "critical", "Warning": "warning", "Info": "info",
            "Attention": "critical", "Accent": "info"}
    out = []
    for n in walk(card["body"]):
        columns = n.get("columns") if n.get("type") == "ColumnSet" else None
        if not columns or len(columns) != 2 or columns[1].get("width") != "stretch":
            continue
        mark, lines = columns[0]["items"][0], columns[1]["items"]
        severity = look.get(mark.get("name") or mark.get("color"))
        out.append((lines[0]["text"], lines[1]["text"] if len(lines) > 1 else "", severity))
    return out


def section_titles(card) -> list[str]:
    """Section headers are the rows with a line above them: icon, title, number of rows."""
    return [next(c for c in n["columns"] if c["width"] == "stretch")["items"][0]["text"]
            for n in walk(card["body"]) if n.get("type") == "ColumnSet" and n.get("separator")]


def tiles(card) -> dict:
    return {n["items"][1]["text"]: n["items"][0]["text"] for n in walk(card["body"])
            if n.get("type") == "Column" and len(n.get("items") or []) == 2 and n["items"][0].get("size") == "ExtraLarge"}


def busy_minute(f):
    f.record(at(restart(), "06:12:28"))
    f.record(at(update("configmaps", "ConfigMap", {"data": {"A": "1"}}, {"data": {"A": "2"}}, name="api-config"), "06:12:31"))
    f.record(at(PARSE(review("CONNECT", "pods", "exec", obj={"command": ["sh"]}, name="api-1")), "06:12:40"))
    f.record(at(PARSE(review("CREATE", "clusterrolebindings", kind="ClusterRoleBinding", ns="", name="temp-admin",
                             user="system:serviceaccount:ci:deployer")), "06:12:55"))
    f.record(at(PARSE(review("CREATE", "services", kind="Service", name="api-public")), "06:12:58"))


def test_webhook_always_allows_and_records(feed):
    f, _ = feed
    client = TestClient(activity.webhook_app)
    r = client.post("/admission", json=review("CONNECT", "pods", "exec", obj={"command": ["bash"]}, uid="abc"))
    assert r.json() == {"apiVersion": "admission.k8s.io/v1", "kind": "AdmissionReview",
                        "response": {"uid": "abc", "allowed": True}}
    assert f.calls_total == 1 and f.latest()[0]["command"] == "bash"
    bad = client.post("/admission", content=b"not json", headers={"content-type": "application/json"})
    assert bad.status_code == 200 and bad.json()["response"]["allowed"] is True


def test_card_shows_window_sections_rows_and_summary(feed):
    f, sent = feed
    busy_minute(f)
    card = f.flush_after(60)
    shown = texts(card)

    assert shown[:3] == ["Cluster activity", "5 events", "CRITICAL"]   # banner: title, count, worst severity
    assert "read-only notice" not in json.dumps(card)
    for part in ("Time Window", "2026-11-25 06:12:00 UTC → 06:13:00 UTC", "Duration", "1 min"):
        assert part in shown, part
    assert section_titles(card) == ["Authentication & Access", "RBAC & Security Changes", "Workload Activities",
                                    "Configuration Changes", "API Activities"]  # empty sections are left out
    assert shown.index("API Activities") < shown.index("Summary")
    assert rows(card) == [
        ("Exec into Pod api-1: `sh`", "06:12:40 · alice@corp · namespace payments", "warning"),
        ("Created ClusterRoleBinding temp-admin", "06:12:55 · ci/deployer (service account)", "critical"),
        ("Restarted Deployment api (rollout restart)", "06:12:28 · alice@corp · namespace payments", "warning"),
        ("Changed ConfigMap api-config (keys: A)", "06:12:31 · alice@corp · namespace payments", "warning"),
        ("Created Service api-public", "06:12:58 · alice@corp · namespace payments", "info")]
    assert tiles(card) == {"Unique Users": "1", "Service Accounts": "1", "Workload Changes": "1",
                           "Configuration Changes": "1", "Security Changes": "1", "Runtime Events": "0",
                           "Pod Access (exec)": "1", "Other API Changes": "1"}
    assert {"1 critical", "3 warning", "1 info"} <= set(shown)
    assert sent[0]["body"][0]["style"] == "attention"  # one critical line makes the banner red
    assert f.flush() is None  # nothing new


def test_fluent_icons_and_no_emoji(feed):
    f, _ = feed
    busy_minute(f)
    card = f.flush_after()
    assert card["version"] == "1.5"   # the Icon element needs it
    assert {"ClipboardTaskList", "Clock", "Timer", "Key", "ShieldLock", "Cube", "Settings", "PlugConnected",
            "ErrorCircle", "Warning", "Info"} <= set(icons(card))
    marks = [n for n in walk(card["body"]) if n.get("type") == "Icon"]
    assert all(n["fallback"] for n in marks)  # a client without the Icon element shows this, or drops the icon
    assert any(isinstance(n["fallback"], dict) and n["fallback"]["text"] == "●" for n in marks)
    assert not re.search("[\U0001F300-\U0001FAFF☀-➿]", json.dumps(card, ensure_ascii=False))


def test_plain_style_has_no_icons_and_the_old_schema(feed, monkeypatch):
    monkeypatch.setattr(cards, "CARD_STYLE", "plain")
    f, _ = feed
    busy_minute(f)
    card = f.flush_after()
    assert card["version"] == "1.2" and icons(card) == [] and "showBorder" not in json.dumps(card)
    assert [severity for _, _, severity in rows(card)] == ["warning", "critical", "warning", "warning", "info"]
    assert tiles(card)["Unique Users"] == "1" and "Workload Activities" in section_titles(card)


def test_header_colour_follows_the_worst_severity(feed):
    f, sent = feed
    f.record(PARSE(review("CREATE", "services", kind="Service")))
    f.flush_after()
    f.record(restart())
    f.flush_after()
    assert [card["body"][0]["style"] for card in sent] == ["accent", "warning"]
    assert [texts(card)[1:3] for card in sent] == [["1 event", "INFO"], ["1 event", "WARNING"]]


def test_window_is_the_time_since_the_last_card(feed):
    f, _ = feed
    assert f.flush_after(60) is None          # a quiet minute still moves the window on
    f.record(PARSE(review("CREATE", "services", kind="Service")))
    shown = texts(f.flush_after(90))
    assert "2026-11-25 06:13:00 UTC → 06:14:30 UTC" in shown and "1 min 30 s" in shown


def test_repeats_and_bulk_actions_are_folded(feed):
    f, _ = feed
    trivy = "system:serviceaccount:trivy-system:trivy-operator"
    for i in range(6):
        f.record(at(PARSE(review("CREATE", "jobs", kind="Job", ns="trivy-system", name=f"scan-{i}", user=trivy,
                                 group="batch")), f"06:12:0{i}"))
    for second in ("10", "15", "20"):  # a drain retries the same eviction while a PodDisruptionBudget blocks it
        f.record(at(PARSE(review("CREATE", "pods", "eviction", "Eviction", name="api-1")), f"06:12:{second}"))
    for name in ("a", "b", "c"):       # three objects are still listed one by one
        f.record(at(PARSE(review("CREATE", "services", kind="Service", name=name)), "06:12:30"))
    card = f.flush_after()
    listed = rows(card)
    assert ("Created 6 × Job: scan-0, scan-1, scan-2 +3 more",
            "06:12:00–06:12:05 · trivy-system/trivy-operator (service account) · namespace trivy-system", "info") in listed
    assert ("Eviction requested for Pod api-1 (x3)", "06:12:10–06:12:20 · alice@corp · namespace payments",
            "warning") in listed
    assert sum(title.startswith("Created Service") for title, _, _ in listed) == 3
    assert texts(card)[1] == "12 events" and tiles(card)["Workload Changes"] == "6"


def test_every_exec_keeps_its_own_line(feed):
    f, _ = feed
    for i in range(5):
        f.record(PARSE(review("CONNECT", "pods", "exec", obj={"command": ["sh"]}, name=f"api-{i}")))
    assert sum(title.startswith("Exec into Pod") for title, _, _ in rows(f.flush_after())) == 5


def test_long_card_keeps_the_most_severe_lines(feed):
    f, _ = feed
    for i in range(40):
        f.record(at(PARSE(review("CREATE", "services", kind="Service", name="api", user=f"user-{i:02d}")), "06:12:10"))
    f.record(at(PARSE(review("DELETE", "namespaces", kind="Namespace", ns="", name="uat")), "06:12:50"))
    card = f.flush_after()
    kept = rows(card)
    assert len(kept) <= activity.MAX_CARD_LINES   # 30 lines at most, fewer when they don't fit a Teams message
    assert f"... and {41 - len(kept)} more. Ask in Teams: @kubesupport activity" in texts(card)
    assert ("Deleted Namespace uat", "06:12:50 · alice@corp", "critical") in kept  # came last, still shown
    assert texts(card)[1] == "41 events" and tiles(card)["Unique Users"] == "41"


def test_card_never_passes_the_teams_size_limit(feed):
    f, _ = feed
    keys = {f"SETTING_WITH_A_RATHER_LONG_NAME_{i:02d}": "1" for i in range(8)}
    for i in range(30):   # 30 different long lines: more than fits in one Teams message
        f.record(at(update("configmaps", "ConfigMap", {"data": {}}, {"data": keys}, name=f"config-{i:02d}",
                           user=f"someone-with-a-long-name-{i:02d}@corp.example"), "06:12:10"))
    f.record(at(PARSE(review("DELETE", "namespaces", kind="Namespace", ns="", name="uat")), "06:12:50"))
    card = f.flush_after()
    assert len(json.dumps(cards.message(card))) <= cards.MAX_CARD_BYTES
    kept = rows(card)
    left_out = next(t for t in texts(card) if t.startswith("... and "))
    assert 10 < len(kept) < 31 and left_out == f"... and {31 - len(kept)} more. Ask in Teams: @kubesupport activity"
    assert ("Deleted Namespace uat", "06:12:50 · alice@corp", "critical") in kept   # the least severe rows go first
    assert tiles(card)["Configuration Changes"] == "31" and "0 info" in texts(card)  # the summary is never cut


def test_status_without_certificate(feed, monkeypatch, tmp_path):
    f, _ = feed
    monkeypatch.setattr(activity, "TLS_DIR", str(tmp_path))
    status = f.status()
    assert status["webhook_certificate"] is False and status["targets"] == ["alert-1"]


# --- runtime events: what the cluster did in the same window ---

def k8s_event(reason, message, seconds_ago, kind="Pod", name="api-1", ns="payments", count=1):
    return NS(reason=reason, message=message, count=count, last_timestamp=NOW - timedelta(seconds=seconds_ago),
              event_time=None, metadata=NS(creation_timestamp=None),
              involved_object=NS(kind=kind, name=name, namespace=ns))


WINDOW = (NOW - timedelta(seconds=60), NOW)


def test_restarts_inside_the_window():
    pods = {"payments": [
        make_pod("api-1", ns="payments", containers=[container(restarts=12, last_reason="OOMKilled", last_exit=137,
                                                               finished_ago=20)]),
        make_pod("api-2", ns="payments", containers=[container(restarts=3, last_reason="Error", last_exit=1,
                                                               finished_ago=600)]),   # before the window
        make_pod("job-1", ns="payments", containers=[container(restarts=1, last_reason="Completed", last_exit=0,
                                                               finished_ago=5)])]}
    items = runtime.restarts(pods, *WINDOW)
    assert [(i["title"], i["meta"]) for i in items] == [
        ("Restarted: Pod api-1, container app (OOMKilled, exit code 137)", "namespace payments · 12 restart(s) so far"),
        ("Restarted: Pod job-1, container app (Completed, exit code 0)", "namespace payments · 1 restart(s) so far")]
    assert [i["severity"] for i in items] == ["warning", "info"] and items[0]["category"] == "runtime"


def test_cluster_events_get_plain_names_and_counts():
    events = [
        k8s_event("BackOff", "Back-off restarting failed container app in pod api-1", 30, count=37),
        k8s_event("BackOff", "Back-off restarting failed container app in pod api-1", 10, count=38),
        k8s_event("BackOff", "Back-off pulling image \"api:9\"", 20, name="api-2"),
        k8s_event("Failed", "Failed to pull image \"api:9\": not found", 20, name="api-2"),
        k8s_event("FailedScheduling", "0/3 nodes are available: insufficient memory", 15, name="api-3"),
        k8s_event("ScalingReplicaSet", "Scaled up replica set api-5d8f7 to 5 from 2", 40, kind="Deployment", name="api"),
        k8s_event("NodeNotReady", "Node is not ready", 25, kind="Node", name="ip-10-0-1-1", ns=""),
        k8s_event("Evicted", "The node was low on resource: memory", 500, name="old"),   # before the window
    ]
    items = {i["title"]: i for i in runtime.cluster_events(events, *WINDOW)}
    assert items["CrashLoopBackOff: Pod api-1"]["meta"] == \
        "namespace payments · Back-off restarting failed container app in pod api-1 · seen 38 times"
    assert {"ImagePullBackOff: Pod api-2", "Image pull failed: Pod api-2", "Scheduling failed: Pod api-3"} <= set(items)
    assert items["Node not ready: Node ip-10-0-1-1"]["meta"] == "Node is not ready"   # no namespace for a node
    scaled = items["Scaled: Deployment api"]
    assert scaled["severity"] == "info" and scaled["meta"].startswith("namespace payments · Scaled up replica set")
    assert len(items) == 6


def test_collect_puts_warnings_first_caps_the_list_and_never_raises(monkeypatch):
    many = [k8s_event("Unhealthy", "Readiness probe failed", 30, name=f"api-{i}") for i in range(20)]
    monkeypatch.setattr(tools, "pods_by_namespace", lambda unchecked=None: {})
    monkeypatch.setattr(tools, "_in_watched", lambda *a, field_selector="", **k: list(many) if "Warning" in field_selector else
                        [k8s_event("SuccessfulRescale", "New size: 5", 5, kind="HorizontalPodAutoscaler", name="api")])
    until = NOW.timestamp()
    items = runtime.collect(until - 60, until)
    assert len(items) == runtime.MAX_ITEMS + 1 and items[0]["title"].startswith("Probe failed: Pod api-")
    assert items[-1]["title"] == "9 more runtime event(s) not listed"   # 8 probe failures and the scaling line

    def broken(unchecked=None):
        raise RuntimeError("api server down")
    monkeypatch.setattr(tools, "pods_by_namespace", broken)
    assert runtime.collect(until - 60, until) == []


def runtime_feed(monkeypatch, mode, items):
    monkeypatch.setattr(activity, "RUNTIME_EVENTS", mode)
    sent, calls, now = [], [], {"t": T0}
    f = activity.ActivityFeed(notify=sent.append, clock=lambda: now["t"],
                              runtime_events=lambda since, until: calls.append((since, until)) or list(items))
    now["t"] += 60
    return f, sent, calls


CRASH = {"category": "runtime", "severity": "warning", "first": datetime(2026, 11, 25, 6, 12, 41, tzinfo=timezone.utc),
         "last": datetime(2026, 11, 25, 6, 12, 41, tzinfo=timezone.utc),
         "title": "Restarted: Pod api-1, container app (OOMKilled, exit code 137)",
         "meta": "namespace payments · 12 restart(s) so far"}


def test_runtime_events_ride_along_with_activity(monkeypatch):
    f, sent, calls = runtime_feed(monkeypatch, "with-activity", [CRASH])
    assert f.flush() is None and calls == []      # nobody did anything: the cluster isn't even asked
    f.record(at(restart(), "06:13:10"))
    card = f.flush()
    shown = texts(card)
    assert calls == [(T0 + 60, T0 + 60)]
    assert section_titles(card) == ["Workload Activities", "Runtime Events"]
    assert (CRASH["title"], "06:12:41 · namespace payments · 12 restart(s) so far", "warning") in rows(card)
    assert shown[1] == "2 events" and tiles(card)["Runtime Events"] == "1" and "Pulse" in icons(card)


def test_runtime_events_alone_or_never(monkeypatch):
    f, sent, calls = runtime_feed(monkeypatch, "always", [CRASH])
    assert section_titles(f.flush()) == ["Runtime Events"] and len(sent) == 1
    f, sent, calls = runtime_feed(monkeypatch, "off", [CRASH])
    f.record(restart())
    assert section_titles(f.flush()) == ["Workload Activities"] and calls == []
