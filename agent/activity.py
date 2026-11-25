"""Cluster activity summary: who did what and when, one Teams card per batch (a minute).

The API server calls POST /admission (HTTPS, 8443) for the requests matched in
deploy/activity-webhook.yaml. We always answer "allowed" and only keep a short event, so
nothing is ever blocked (failurePolicy is Ignore as well, in case we're down).

Recorded: exec / attach / port-forward / debug containers, rollout restarts and every other
change to a workload, scaling, Helm releases, ConfigMap and Secret changes, pods deleted or
evicted by hand, node cordons, RBAC, and created / changed / deleted objects of every other
kind the webhook rules send us. The card adds what the cluster itself did in the same
window (runtime.py): restarts, crash loops, evictions, scaling.

An event only says which object, which fields or keys changed, and who did it. Values are
never copied out of an object. For a Secret we don't even keep the key names.

What an admission webhook never sees: logins, console access and read-only requests
(get / list / watch), the client's address and whether it was kubectl or a UI. Those are
only in the API server's audit log.
"""
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import cards
import runtime
import teams
import timefmt
from tools import redact

logger = logging.getLogger("kubesupport.activity")


def _list(value: str) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _float(value: str, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


DEFAULT_IGNORE_USERS = ("system:node:,system:kube-,system:apiserver,system:serviceaccount:kube-system:,"
                        "eks:,system:serviceaccount:kubesupport:")
ENABLED = os.getenv("ACTIVITY_ENABLED", "true").strip().lower() in ("1", "true", "yes")
BATCH_SECONDS = _float(os.getenv("ACTIVITY_BATCH_SECONDS", "60"), 60.0)
IGNORE_USERS = _list(os.getenv("ACTIVITY_IGNORE_USERS", DEFAULT_IGNORE_USERS))
IGNORE_NAMESPACES = set(_list(os.getenv("ACTIVITY_IGNORE_NAMESPACES", "kube-node-lease")))
IGNORE_KINDS = {k.lower() for k in _list(os.getenv("ACTIVITY_IGNORE_KINDS", ""))}   # e.g. "Pod,Job"
# runtime events on the card: "with-activity" = only on a card that is sent anyway,
# "always" = they can cause a card on their own, "off" = never
RUNTIME_EVENTS = os.getenv("ACTIVITY_RUNTIME_EVENTS", "with-activity").strip().lower() or "with-activity"
TLS_DIR = os.getenv("WEBHOOK_TLS_DIR", "/etc/kubesupport/webhook-tls")
TARGETS = teams.parse_targets(os.getenv("TEAMS_ACTIVITY_WEBHOOK_URLS", ""), "activity") or teams.ALERT_TARGETS
MAX_CARD_LINES = 30
MAX_PENDING = 2000      # cap between two cards, anything above is counted and dropped
MAX_DETAIL = 400
BULK = 4                # one caller doing the same thing to this many objects becomes one line
SERVER_ERROR = None     # set by main.py if the 8443 server didn't come up

CONNECT_ACTIONS = {"exec": "exec", "attach": "attach", "portforward": "port-forward"}
RBAC = {"roles", "rolebindings", "clusterroles", "clusterrolebindings"}
SECURITY = RBAC | {"serviceaccounts", "securitycontextconstraints"}
CONFIG = {"configmaps", "secrets", "namespaces", "resourcequotas", "limitranges"}
WORKLOADS = {"deployments", "statefulsets", "daemonsets"}
WORKLOAD = WORKLOADS | {"jobs", "cronjobs", "replicasets", "pods"}
ADMIN = {"nodes", "networkpolicies", "storageclasses", "priorityclasses", "ingressclasses",
         "customresourcedefinitions", "persistentvolumes", "clusteroperators", "clusterversions"}
SCALE_KINDS = {"deployments": "Deployment", "statefulsets": "StatefulSet", "replicasets": "ReplicaSet"}
# sections of the card, in this order. Everything that fits nowhere else is an API activity.
CATEGORIES = [("access", "Authentication & Access"),
              ("security", "RBAC & Security Changes"),
              ("workload", "Workload Activities"),
              ("runtime", "Runtime Events"),
              ("config", "Configuration Changes"),
              ("api", "API Activities"),
              ("admin", "Administrative Actions")]

# Severity. Critical: these hand out cluster-wide rights or change how the whole cluster behaves.
CRITICAL = {"clusterrolebindings", "securitycontextconstraints", "storageclasses", "priorityclasses",
            "ingressclasses", "customresourcedefinitions", "clusteroperators", "clusterversions"}
CRITICAL_WHEN_DELETED = {"namespaces", "nodes", "persistentvolumes"}
ROUTINE_WHEN_CREATED = {"jobs", "pods", "configmaps", "namespaces"}   # info, like every created "api" object
SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}

RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"     # what `kubectl rollout restart` sets on the pod template
# these change with every apply or on their own, they say nothing about what somebody did
NOISY_ANNOTATIONS = {"kubectl.kubernetes.io/last-applied-configuration", "deployment.kubernetes.io/revision",
                     "control-plane.alpha.kubernetes.io/leader", "endpoints.kubernetes.io/last-change-trigger-time",
                     "meta.helm.sh/release-name", "meta.helm.sh/release-namespace"}
DATA_SECTIONS = ("data", "binaryData", "stringData")
HELM_RELEASE = re.compile(r"^sh\.helm\.release\.v1\.(.+)\.v(\d+)$")   # helm keeps each revision in a Secret
VERBS = {"evicted": "requested eviction of"}     # in a sentence: "alice requested eviction of Pod x"
HEADLINE = {"evicted": "Eviction requested for", "exec": "Exec into", "attach": "Attach to",
            "port-forward": "Port-forward to", "debug": "Debug container started in"}   # the rest: Created, Restarted, ...
SERVICE_ACCOUNT = "system:serviceaccount:"
_ASSUMED_ROLE = re.compile(r"^arn:aws[\w-]*:sts::\d+:assumed-role/([^/]+)/(.+)$")
_IAM_USER = re.compile(r"^arn:aws[\w-]*:iam::\d+:user/(?:.*/)?([^/]+)$")
_SSO_ROLE = re.compile(r"^AWSReservedSSO_(.+)_[0-9a-f]{16}$")


def tls_files() -> tuple[str, str] | None:
    """Cert and key paths from the kubesupport-webhook-tls mount, None if they aren't there."""
    cert, key = os.path.join(TLS_DIR, "tls.crt"), os.path.join(TLS_DIR, "tls.key")
    return (cert, key) if os.path.isfile(cert) and os.path.isfile(key) else None


# --- comparing two versions of an object (names only, never values) ---

def _meta(obj, key: str) -> dict:
    return ((obj or {}).get("metadata") or {}).get(key) or {}


def _name_of(obj) -> str:
    meta = (obj or {}).get("metadata") or {}
    if meta.get("name"):
        return meta["name"]
    return f"{meta['generateName']}*" if meta.get("generateName") else ""   # name isn't generated yet at admission


def _changed_keys(old, new) -> list[str]:
    old, new = old or {}, new or {}
    return sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))


def _some(names: list, limit: int = 6) -> str:
    return ", ".join(names[:limit]) + (f" +{len(names) - limit} more" if len(names) > limit else "")


def _template(obj) -> dict:
    return ((obj or {}).get("spec") or {}).get("template") or {}


def _containers(obj) -> dict:
    spec = _template(obj).get("spec") or {}
    return {c.get("name"): c for c in (spec.get("initContainers") or []) + (spec.get("containers") or [])}


def _env(container: dict) -> dict:
    # only used to see which variables differ, the values never leave this function
    return {e.get("name"): (e.get("value"), e.get("valueFrom")) for e in container.get("env") or []}


def _resource_changes(old: dict, new: dict) -> str:
    parts = []
    for section in ("requests", "limits"):
        was, now = (old or {}).get(section) or {}, (new or {}).get(section) or {}
        parts += [f"{k} {section[:-1]} {was.get(k, '-')} → {now.get(k, '-')}" for k in _changed_keys(was, now)]
    return ", ".join(parts)


def _restarted(old, new) -> bool:
    stamp = _meta(_template(new), "annotations").get(RESTARTED_AT)
    return bool(stamp) and stamp != _meta(_template(old), "annotations").get(RESTARTED_AT)


def _workload_changes(old, new) -> list[str]:
    """What changed between two versions of a Deployment / StatefulSet / DaemonSet, apart
    from a rollout restart."""
    changes = []
    was, now = _containers(old), _containers(new)
    for name, c in now.items():
        if name not in was:
            changes.append(f"container {name} added ({c.get('image')})")
            continue
        before = was[name]
        if before.get("image") != c.get("image"):
            changes.append(f"image {name}: {before.get('image')} → {c.get('image')}")
        env = _changed_keys(_env(before), _env(c))
        if env or before.get("envFrom") != c.get("envFrom"):
            changes.append(f"env {name}: {_some(env) or 'envFrom'}")
        if before.get("resources") != c.get("resources"):
            changes.append(f"resources {name}: {_resource_changes(before.get('resources'), c.get('resources'))}")
        other = [k for k in _changed_keys(before, c) if k not in ("image", "env", "envFrom", "resources")]
        if other:
            changes.append(f"{name}: {_some(other)} changed")
    changes += [f"container {name} removed" for name in was if name not in now]

    old_spec, new_spec = (old or {}).get("spec") or {}, (new or {}).get("spec") or {}
    if new_spec.get("replicas") is not None and old_spec.get("replicas") != new_spec.get("replicas"):
        changes.append(f"replicas {old_spec.get('replicas')} → {new_spec.get('replicas')}")

    pod = [k for k in _changed_keys(_template(old).get("spec"), _template(new).get("spec"))
           if k not in ("containers", "initContainers")]
    if pod:
        changes.append(f"pod spec: {_some(pod)} changed")   # volumes, nodeSelector, tolerations, serviceAccountName, ...
    if _meta(_template(old), "labels") != _meta(_template(new), "labels"):
        changes.append("pod labels changed")
    notes = [k for k in _changed_keys(_meta(_template(old), "annotations"), _meta(_template(new), "annotations"))
             if k != RESTARTED_AT]
    if notes:
        changes.append(f"pod annotations: {_some(notes)}")

    for key in _changed_keys(old_spec, new_spec):
        if key == "paused":
            changes.append("rollout paused" if new_spec.get("paused") else "rollout resumed")
        elif key not in ("template", "replicas"):
            changes.append(f"{key} changed")   # strategy, selector, volumeClaimTemplates, ...
    return changes


def _object_changes(resource: str, old: dict, new: dict) -> list[str]:
    """Which parts of an object differ: field names, data keys, label and annotation keys.
    metadata (other than labels and annotations) and status are ignored."""
    changes, data_keys = [], set()
    for key in _changed_keys(old, new):
        if key in ("metadata", "status", "apiVersion", "kind"):
            continue
        was, now = old.get(key), new.get(key)
        if not isinstance(was, dict) and not isinstance(now, dict):
            changes.append(key)
            continue
        inner = _changed_keys(was if isinstance(was, dict) else {}, now if isinstance(now, dict) else {})
        if key in DATA_SECTIONS:
            data_keys.update(inner)
        else:
            changes += [f"{key}.{k}" for k in inner[:6]] + ([f"+{len(inner) - 6} more in {key}"] if len(inner) > 6 else [])
    if data_keys and resource == "secrets":
        changes.append(f"{len(data_keys)} key(s) changed")   # not even the key names for a Secret
    elif data_keys:
        changes.append(f"keys: {_some(sorted(data_keys), 8)}")
    labels = _changed_keys(_meta(old, "labels"), _meta(new, "labels"))
    if labels:
        changes.append(f"labels: {_some(labels)}")
    notes = [k for k in _changed_keys(_meta(old, "annotations"), _meta(new, "annotations")) if k not in NOISY_ANNOTATIONS]
    if notes:
        changes.append(f"annotations: {_some(notes)}")
    return changes


# --- AdmissionReview -> event ---

def _category(resource: str) -> str:
    for category, resources in (("security", SECURITY), ("config", CONFIG), ("workload", WORKLOAD), ("admin", ADMIN)):
        if resource in resources:
            return category
    return "api"


def _severity(resource: str, category: str, action: str, new) -> str:
    if resource in CRITICAL or (action == "deleted" and resource in CRITICAL_WHEN_DELETED):
        return "critical"
    if resource == "rolebindings" and ((new or {}).get("roleRef") or {}).get("name") == "cluster-admin":
        return "critical"   # cluster-admin handed out inside a namespace
    if action == "created" and (category == "api" or resource in ROUTINE_WHEN_CREATED):
        return "info"
    return "warning"


def _pod_subresource(operation: str, sub: str, old, new) -> dict | None:
    if operation == "CONNECT" and sub in CONNECT_ACTIONS:
        options = new or {}
        return dict(category="access", action=CONNECT_ACTIONS[sub], kind="Pod",
                    container=options.get("container") or "",
                    command=redact(" ".join(options.get("command") or []))[:200],
                    ports=",".join(str(p) for p in options.get("ports") or []))
    if sub == "eviction" and operation == "CREATE":     # kubectl drain
        return dict(category="admin", action="evicted", kind="Pod")
    if sub == "ephemeralcontainers" and operation == "UPDATE":     # kubectl debug
        known = {c.get("name") for c in ((old or {}).get("spec") or {}).get("ephemeralContainers") or []}
        added = [c for c in ((new or {}).get("spec") or {}).get("ephemeralContainers") or [] if c.get("name") not in known]
        c = added[-1] if added else {}
        return dict(category="access", action="debug", kind="Pod", container=c.get("name") or "",
                    image=c.get("image") or "", command=redact(" ".join(c.get("command") or []))[:200])
    return None


def _updated(resource: str, kind: str, old, new, name: str) -> dict | None:
    if resource in WORKLOADS:
        changes = _workload_changes(old, new)
        if _restarted(old, new):
            if not changes:
                return dict(category="workload", action="restarted", kind=kind, detail="rollout restart")
            changes.insert(0, "rollout restart")
        if not changes:
            return None  # only metadata or status moved
        return dict(category="workload", action="updated", kind=kind, detail="; ".join(changes)[:MAX_DETAIL])
    if resource == "secrets" and HELM_RELEASE.match(name or ""):
        return None  # helm relabels its own history on every upgrade
    if old is None or new is None:
        changes = []    # nothing to compare with, report it without detail
    else:
        changes = _object_changes(resource, old, new)
        if not changes:
            return None  # no visible change (status, managedFields, noisy annotations)
    action = "changed"
    if resource == "nodes" and "spec.unschedulable" in changes:
        changes.remove("spec.unschedulable")
        action = "cordoned" if (new.get("spec") or {}).get("unschedulable") else "uncordoned"
    return dict(category=_category(resource), action=action, kind=kind, detail=", ".join(changes)[:MAX_DETAIL])


def _classify(operation: str, resource: str, sub: str, kind: str, old, new, name: str) -> dict | None:
    if resource == "pods" and sub:
        return _pod_subresource(operation, sub, old, new)
    if sub == "scale":
        was, now = ((old or {}).get("spec") or {}).get("replicas"), ((new or {}).get("spec") or {}).get("replicas")
        if operation != "UPDATE" or was == now:
            return None
        return dict(category="workload", action="scaled", kind=SCALE_KINDS.get(resource, kind), detail=f"{was} → {now}")
    if sub:
        return None
    if operation == "UPDATE":
        return _updated(resource, kind, old, new, name)
    action = {"CREATE": "created", "DELETE": "deleted"}.get(operation)
    if not action:
        return None
    helm = HELM_RELEASE.match(name or "") if resource == "secrets" else None
    if helm:
        if operation != "CREATE":
            return None  # helm prunes old revisions by itself
        return dict(category="workload", action="deployed", kind="Helm release", name=helm.group(1),
                    detail=f"revision {helm.group(2)}", severity="warning")
    found = dict(category=_category(resource), action=action, kind=kind)
    if resource == "pods" and operation == "CREATE":
        images = [c.get("image") for c in ((new or {}).get("spec") or {}).get("containers") or [] if c.get("image")]
        found["detail"] = _some(images, 3)
    return found


def _session(user_info: dict) -> str:
    """EKS puts the IAM session behind a request into userInfo.extra. With a shared role that
    is the only thing that tells two people apart."""
    names = ((user_info or {}).get("extra") or {}).get("sessionName") or []
    return names[0] if isinstance(names, list) and names else (names if isinstance(names, str) else "")


def parse_admission(review: dict) -> dict | None:
    """Event for one AdmissionReview, or None if it's filtered or not worth reporting.
    Only names and the user are copied out, never the object body."""
    req = review.get("request") or {}
    if req.get("dryRun"):
        return None
    user = (req.get("userInfo") or {}).get("username", "") or "unknown"
    if any(user.startswith(prefix) for prefix in IGNORE_USERS):
        return None
    namespace = req.get("namespace") or ""
    if namespace in IGNORE_NAMESPACES:
        return None
    operation = req.get("operation", "")
    resource = (req.get("resource") or {}).get("resource", "")
    old, new = req.get("oldObject"), req.get("object")
    name = req.get("name") or _name_of(new) or _name_of(old)
    found = _classify(operation, resource, req.get("subResource") or "", (req.get("kind") or {}).get("kind", ""),
                      old, new, name)
    if not found or str(found.get("kind", "")).lower() in IGNORE_KINDS:
        return None
    found.setdefault("severity", _severity(resource, found["category"], found["action"], new))
    return {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "user": user,
            "session": _session(req.get("userInfo")), "namespace": namespace, "name": name,
            "operation": operation, **found}


def who(event: dict) -> str:
    """The caller the way people know them. The full user name stays in the event.
      system:serviceaccount:ci:deployer            -> ci/deployer (service account)
      arn:aws:sts::<account>:assumed-role/AWSReservedSSO_Admin_<id>/<session>, IAM session jaya@corp
                                                   -> jaya@corp (Admin)
      arn:aws:iam::<account>:user/ravi             -> ravi (IAM user)"""
    user, session = event.get("user") or "unknown", event.get("session") or ""
    if user.startswith(SERVICE_ACCOUNT):
        namespace, _, name = user[len(SERVICE_ACCOUNT):].partition(":")
        return f"{namespace}/{name} (service account)"
    role = _ASSUMED_ROLE.match(user)
    if role:
        sso = _SSO_ROLE.match(role.group(1))
        return f"{session or role.group(2)} ({sso.group(1) if sso else role.group(1)})"
    iam = _IAM_USER.match(user)
    if iam:
        return f"{iam.group(1)} (IAM user)"
    return f"{user} ({session})" if session and session.lower() not in user.lower() else user


def _target(event: dict) -> str:
    return f"{event.get('kind', '')} {event.get('name', '')}".strip()


def _tail(event: dict) -> str:
    """What comes after the object: what changed, or for exec the container and the command."""
    if event.get("category") != "access":
        return f" ({event['detail']})" if event.get("detail") else ""
    if event.get("action") == "debug":
        extra = ", ".join(x for x in (event.get("container"), event.get("image")) if x)
        tail = f" ({extra})" if extra else ""
    else:
        tail = f" (container {event['container']})" if event.get("container") else ""
    if event.get("command"):
        tail += f": `{event['command']}`"
    if event.get("ports"):
        tail += f" ports {event['ports']}"
    return tail


def describe(event: dict) -> str:
    """All of it in one line: 'alice@corp restarted Deployment api in namespace payments (rollout restart)'"""
    action = event.get("action", "")
    if event.get("category") == "access":
        verb = "started a debug container in" if action == "debug" else f"{action} into"
    else:
        verb = VERBS.get(action, action)
    where = f" in namespace {event['namespace']}" if event.get("namespace") else ""
    return f"{who(event)} {verb} {_target(event)}{where}{_tail(event)}"


def headline(event: dict) -> str:
    """What happened, for the card: 'Restarted Deployment api (rollout restart)'. Who and where go in byline()."""
    action = event.get("action", "")
    return f"{HEADLINE.get(action, action.capitalize())} {_target(event)}{_tail(event)}"


def byline(event: dict) -> str:
    return who(event) + (f" · namespace {event['namespace']}" if event.get("namespace") else "")


# --- from events to the lines and numbers on the card ---

def _worst(severities) -> str:
    return min(severities, key=lambda s: SEVERITY_RANK.get(s, 2), default="info")


def _fold(events: list[dict]) -> list[dict]:
    """Lines for a batch. The same action several times becomes one line with a count, and one
    caller doing the same thing to BULK or more objects becomes one line naming a few of them."""
    same = {}
    for e in events:
        category = e.get("category") if e.get("category") in dict(CATEGORIES) else "api"
        entry = same.setdefault((category, describe(e)), {
            "category": category, "title": headline(e), "meta": byline(e), "count": 0,
            "severity": e.get("severity", "info"), "first": e.get("time"), "last": e.get("time"),
            "name": e.get("name", ""), "bulk": (category, who(e), e.get("action"), e.get("kind"), e.get("namespace"))})
        entry["count"] += 1
        entry["last"] = e.get("time") or entry["last"]
    by_bulk = {}
    for entry in same.values():
        by_bulk.setdefault(entry["bulk"], []).append(entry)
    lines = []
    for (category, _caller, action, kind, _namespace), entries in by_bulk.items():
        if category == "access" or len(entries) < BULK:   # every exec stays its own line
            for entry in entries:
                entry["title"] += f" (x{entry['count']})" if entry["count"] > 1 else ""
            lines += entries
            continue
        total = sum(entry["count"] for entry in entries)
        verb = HEADLINE.get(action, str(action or "").capitalize())
        lines.append({"category": category, "severity": _worst(entry["severity"] for entry in entries),
                      "first": entries[0]["first"], "last": entries[-1]["last"], "meta": entries[0]["meta"],
                      "title": f"{verb} {total} × {kind}: {_some([entry['name'] for entry in entries], 3)}"})
    return lines


def _at(line: dict) -> float:
    when = timefmt.parse(line.get("first"))
    return when.timestamp() if when else 0.0


def _when(line: dict) -> str:
    """'12:34:55', or '12:34:55–12:35:04' for a folded line. The zone is in the card's time window."""
    first, last = timefmt.clock(line.get("first"), zone=False), timefmt.clock(line.get("last"), zone=False)
    return f"{first}–{last}" if first and last and first != last else (last or first)


def card_sections(lines: list[dict]) -> tuple[list, int, str]:
    """(sections for the card, lines left out, worst severity). When there are more lines than
    fit, the most severe survive; inside a section they are in time order."""
    ranked = sorted(lines, key=lambda line: (SEVERITY_RANK.get(line.get("severity"), 2), _at(line)))
    shown = sorted(ranked[:MAX_CARD_LINES], key=_at)
    sections = []
    for category, title in CATEGORIES:
        rows = [{"severity": line.get("severity", "info"), "when": _when(line), "title": line["title"],
                 "meta": line.get("meta", "")} for line in shown if line["category"] == category]
        if rows:
            sections.append({"key": category, "title": title, "rows": rows})
    return sections, len(lines) - len(shown), _worst(line.get("severity") for line in lines)


def _summary(events: list[dict], lines: list[dict]) -> dict:
    """The numbers under the card: {"tiles": [(label, number), ...], "severity": {name: lines}}."""
    callers = {(e.get("user") or "unknown", e.get("session") or "") for e in events}
    accounts = {c for c in callers if c[0].startswith(SERVICE_ACCOUNT)}
    per = {category: sum(1 for e in events if e.get("category") == category) for category, _ in CATEGORIES}
    per["runtime"] = sum(1 for line in lines if line["category"] == "runtime")
    tiles = [("Unique Users", len(callers - accounts)), ("Service Accounts", len(accounts)),
             ("Workload Changes", per["workload"]), ("Configuration Changes", per["config"]),
             ("Security Changes", per["security"]), ("Runtime Events", per["runtime"])]
    # the rest only when there is something to count
    tiles += [(label, per[category]) for category, label in (
        ("access", "Pod Access (exec)"), ("admin", "Administrative Actions")) if per[category]]
    other = len(events) - sum(per[c] for c in ("security", "workload", "config", "access", "admin"))
    if other:
        tiles.append(("Other API Changes", other))
    return {"tiles": tiles,
            "severity": {s: sum(1 for line in lines if line.get("severity", "info") == s) for s in SEVERITY_RANK}}


# --- batching ---

class ActivityFeed:
    def __init__(self, batch_seconds=BATCH_SECONDS, notify=None, clock=time.time, runtime_events=None):
        self.batch_seconds = batch_seconds
        self._notify = notify or (lambda card: teams.post_card(TARGETS, card) if TARGETS else [])
        self._clock = clock
        self._runtime = runtime_events or runtime.collect
        self._lock = threading.Lock()
        self.pending: list[dict] = []
        self.recent = deque(maxlen=500)
        self.calls_total = 0
        self.events_total = 0
        self.dropped_total = 0
        self.last_call = None
        self.last_sent = None
        self._window_start = clock()    # the next card covers everything from here on
        self._stop = threading.Event()
        self._thread = None

    def seen_call(self):
        with self._lock:
            self.calls_total += 1
            self.last_call = self._clock()

    def record(self, event: dict):
        with self._lock:
            self.events_total += 1
            self.recent.append(event)
            if len(self.pending) >= MAX_PENDING:
                self.dropped_total += 1
                return
            self.pending.append(event)

    def flush(self) -> dict | None:
        """Send what happened since the last flush as one card. No card when nothing happened."""
        now = self._clock()
        with self._lock:
            events, self.pending = self.pending, []
            since, self._window_start = self._window_start, now
        cluster = []
        if RUNTIME_EVENTS == "always" or (events and RUNTIME_EVENTS != "off"):
            cluster = self._runtime(since, now)
        if not events and not cluster:
            return None
        lines = _fold(events) + cluster
        sections, more, worst = card_sections(lines)
        card = cards.activity_card(sections, total=len(events) + len(cluster), more=more, severity=worst,
                                   start=since, end=now, summary=_summary(events, lines))
        self._notify(card)
        self.last_sent = self._clock()
        return card

    def run(self):
        while not self._stop.wait(self.batch_seconds):
            try:
                self.flush()
            except Exception:
                logger.exception("Sending the activity card failed")
        self.flush()  # last batch before shutdown

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="activity", daemon=True)
        self._thread.start()

    def stop(self, wait_seconds: float = 10.0):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=wait_seconds)

    def latest(self, n: int = 20) -> list[dict]:
        with self._lock:
            return list(self.recent)[-n:]

    def status(self) -> dict:
        with self._lock:
            return {
                "enabled": ENABLED,
                "webhook_certificate": tls_files() is not None,
                "webhook_server_error": SERVER_ERROR,
                "events_dropped_total": self.dropped_total,
                "webhook_calls_total": self.calls_total,
                "last_webhook_call_epoch": self.last_call,
                "events_total": self.events_total,
                "pending": len(self.pending),
                "last_card_sent_epoch": self.last_sent,
                "batch_seconds": self.batch_seconds,
                "runtime_events": RUNTIME_EVENTS,
                "targets": [label for label, _ in TARGETS],
            }


FEED = ActivityFeed()


# --- webhook app (8443) ---

webhook_app = FastAPI(title="kubesupport activity webhook", docs_url=None, redoc_url=None, openapi_url=None)


@webhook_app.post("/admission")
async def admission(request: Request):
    """Always allows. Records the request if it's one we report."""
    uid = ""
    try:
        review = await request.json()
        uid = (review.get("request") or {}).get("uid", "")
        FEED.seen_call()
        event = parse_admission(review)
        if event:
            FEED.record(event)
    except Exception as e:  # we must never be the reason an API request fails
        logger.warning("Could not read an admission request: %s", type(e).__name__)
    return JSONResponse({"apiVersion": "admission.k8s.io/v1", "kind": "AdmissionReview",
                         "response": {"uid": uid, "allowed": True}})
