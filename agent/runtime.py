"""Runtime events for the activity summary: what the cluster itself did in a time window.

Container restarts (with the reason and exit code) come from pod statuses. Crash loops,
image pull trouble, evictions, failed scheduling, node problems and scaling come from the
Kubernetes Events API. Nothing is remembered between calls, each call only looks at the
window it is given.
"""
import logging
from datetime import datetime, timezone

import tools

logger = logging.getLogger("kubesupport.runtime")

MAX_ITEMS = 12      # runtime lines per card, the rest is counted
NORMAL_REASONS = ("ScalingReplicaSet", "SuccessfulRescale")    # Normal events worth a line. Warnings are all taken.
LABELS = {"OOMKilling": "OOMKilled", "FailedScheduling": "Scheduling failed", "Unhealthy": "Probe failed",
          "NodeNotReady": "Node not ready", "FailedMount": "Volume mount failed", "FailedCreate": "Cannot create pods",
          "BackoffLimitExceeded": "Job failed", "ScalingReplicaSet": "Scaled", "SuccessfulRescale": "Autoscaled"}
INFO = {"Scaled", "Autoscaled"}


def _utc(value) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _label(reason: str, message: str) -> str:
    text = message.lower()
    if reason == "BackOff":     # the kubelet uses one reason for both
        return "ImagePullBackOff" if "pulling image" in text else "CrashLoopBackOff"
    if reason == "Failed" and "image" in text:
        return "Image pull failed"
    return LABELS.get(reason, reason)


def _item(first, last, severity: str, title: str, meta: str = "") -> dict:
    """One line for the card: title says what happened to which object, meta where and why."""
    return {"category": "runtime", "severity": severity, "first": first, "last": last, "title": title, "meta": meta}


def restarts(pods_by_ns: dict, since: datetime, until: datetime) -> list[dict]:
    """Containers that terminated inside the window and are restarted by the kubelet."""
    items = []
    for ns, pods in pods_by_ns.items():
        for p in pods:
            for c in list(p.status.init_container_statuses or []) + list(p.status.container_statuses or []):
                last = c.last_state.terminated if c.last_state else None
                at = _utc(last.finished_at) if last else None
                if not at or not since <= at <= until:
                    continue
                reason = last.reason or "Error"
                items.append(_item(at, at, "info" if reason == "Completed" else "warning",
                                   f"Restarted: Pod {p.metadata.name}, container {c.name} "
                                   f"({reason}, exit code {last.exit_code})",
                                   f"namespace {ns} · {c.restart_count} restart(s) so far"))
    return items


def cluster_events(events: list, since: datetime, until: datetime) -> list[dict]:
    """Kubernetes events inside the window, one line per (what, object) with a count."""
    grouped = {}
    for e in events:
        at = _utc(e.last_timestamp or e.event_time or (e.metadata.creation_timestamp if e.metadata else None))
        obj = e.involved_object
        if not at or not obj or not since <= at <= until:
            continue
        key = (_label(e.reason or "", e.message or ""), obj.kind, obj.name, obj.namespace or "")
        g = grouped.setdefault(key, {"first": at, "last": at, "seen": 0, "message": ""})
        g["first"], g["last"] = min(g["first"], at), max(g["last"], at)
        g["seen"] = max(g["seen"], e.count or 1)    # the event's own counter, since it first happened
        g["message"] = (e.message or "").strip().replace("\n", " ")
    items = []
    for (label, kind, name, ns), g in grouped.items():
        meta = [f"namespace {ns}"] if ns else []
        if g["message"]:
            meta.append(tools.redact(g["message"])[:160])
        if g["seen"] > 1:
            meta.append(f"seen {g['seen']} times")
        items.append(_item(g["first"], g["last"], "info" if label in INFO else "warning",
                           f"{label}: {kind} {name}", " · ".join(meta)))
    return items


def collect(since: float, until: float) -> list[dict]:
    """Runtime lines between two epoch times, warnings first. Never raises: when the cluster
    can't be read the summary simply has no runtime section."""
    start, end = datetime.fromtimestamp(since, timezone.utc), datetime.fromtimestamp(until, timezone.utc)
    items, unchecked = [], set()
    try:
        items += restarts(tools.pods_by_namespace(unchecked), start, end)
        events = []
        for selector in ("type=Warning", *(f"reason={r}" for r in NORMAL_REASONS)):
            events += tools._in_watched(tools.core.list_event_for_all_namespaces, tools.core.list_namespaced_event,
                                        "events", unchecked, field_selector=selector)
        items += cluster_events(events, start, end)
    except Exception as e:
        logger.warning("Could not read runtime events: %s", type(e).__name__)
    items.sort(key=lambda i: (i["severity"] != "warning", i["first"]))
    if len(items) > MAX_ITEMS:
        rest = items[MAX_ITEMS:]
        items = items[:MAX_ITEMS] + [_item(rest[0]["first"], rest[-1]["last"], "info",
                                           f"{len(rest)} more runtime event(s) not listed")]
    return items
