"""Adaptive Cards for Teams.

Posted to Workflows webhooks, which want a message with Adaptive Card attachments. Text gets
truncated so a card stays under Teams' ~28 KB limit.

Every card is built the same way: a coloured banner (icon, title, a quieter line with the
cluster name, a short tag on the right), then facts and sections with a small icon in front
of each heading.

The icons are Teams' Fluent icons (the Icon element, Adaptive Card schema 1.5). Each icon
carries a fallback, so a client that doesn't know the element shows a coloured dot or
nothing in its place. With CARD_STYLE "plain" no icons are sent at all and the cards are
schema 1.2, which every Teams client and workflow can show.
"""
import json
import os
import re

import boundaries
import timefmt

CLUSTER_NAME = os.getenv("CLUSTER_NAME", "").strip()
CARD_STYLE = os.getenv("CARD_STYLE", "rich").strip().lower() or "rich"    # rich: Fluent icons. plain: schema 1.2, no icons
MAX_CARD_BYTES = 24000

SEV_STYLE = {"SEV1": "attention", "SEV2": "warning", "SEV3": "accent", "SEV4": "good"}
SEV_COLOR = {"SEV1": "Attention", "SEV2": "Warning", "SEV3": "Accent", "SEV4": "Good"}
# Fluent icon names (https://github.com/microsoft/fluentui-system-icons). All of these exist in the catalog.
SEVERITY_LOOK = {"critical": ("ErrorCircle", "Attention"), "warning": ("Warning", "Warning"), "info": ("Info", "Accent")}
ACTIVITY_SEV = {"critical": "SEV1", "warning": "SEV2", "info": "SEV3"}    # the activity card's banner colours
SECTION_ICONS = {"access": "Key", "console": "Desktop", "security": "ShieldLock", "workload": "Cube",
                 "runtime": "Pulse", "config": "Settings", "api": "PlugConnected", "admin": "Wrench"}
TILES_PER_ROW = 3


# --- building blocks ---

def _t(text, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _text(text, limit=1500, **props) -> dict:
    return {"type": "TextBlock", "text": _t(text, limit), "wrap": True, **props}


def _facts(pairs) -> dict:
    return {"type": "FactSet", "facts": [{"title": k, "value": _t(v, 300)} for k, v in pairs if v]}


def _bullets(items, limit_items=5, limit_chars=400) -> dict:
    lines = [f"- {_t(i, limit_chars)}" for i in (items or [])[:limit_items]]
    return _text("\n".join(lines) or "-", limit=limit_items * (limit_chars + 4))


def _rich() -> bool:
    return CARD_STYLE != "plain"


def _icon(name: str, color: str = "Default", size: str = "Small", fallback: dict | None = None) -> dict | None:
    """A Fluent icon. In the plain style it is replaced by the fallback (or left out), and a
    client that doesn't know the Icon element does the same on its own."""
    if not _rich():
        return fallback
    return {"type": "Icon", "name": name, "size": size, "style": "Filled", "color": color, "fallback": fallback or "drop"}


def _dot(color: str) -> dict:
    return {"type": "TextBlock", "text": "●", "color": color, "size": "Small", "wrap": False}


def _column(items: list, width: str = "auto", **props) -> dict:
    return {"type": "Column", "width": width, "items": [i for i in items if i], **props}


def _columns(columns: list, **props) -> dict:
    return {"type": "ColumnSet", "columns": [c for c in columns if c["items"]], **props}


def _labelled(label: str, value: str) -> list:
    return [_text(label, 40, size="Small", isSubtle=True), _text(value, 120, weight="Bolder", spacing="None")]


def _banner(title: str, icon: str, severity: str | None = None, subtitle: str = "", tag: str = "") -> dict:
    """The strip on top of every card: an icon, the title, a quieter line under it (cluster
    name first) and a short tag on the right. severity (SEV1..SEV4) picks the colours."""
    colour = SEV_COLOR.get(severity or "", "Default")
    under = " · ".join(x for x in (CLUSTER_NAME, subtitle) if x)
    lines = [_text(title, 300, weight="Bolder", size="Large" if len(str(title)) <= 40 else "Medium", color=colour)]
    if under:
        lines.append(_text(under, 300, isSubtle=True, spacing="None"))
    return {"type": "Container", "style": SEV_STYLE.get(severity or "", "emphasis"), "bleed": True, "items": [_columns([
        _column([_icon(icon, colour, "Large")], verticalContentAlignment="Center"),
        _column(lines, width="stretch"),
        _column([_text(tag, 20, weight="Bolder", size="Small", color=colour, wrap=False)] if tag else [],
                verticalContentAlignment="Center")])]}


def _heading(title: str, icon: str, count: int | None = None) -> dict:
    """A section heading with a line above it: icon, title, and optionally how many rows follow."""
    return _columns([_column([_icon(icon, "Accent")], verticalContentAlignment="Center"),
                     _column([_text(title, 80, weight="Bolder")], width="stretch"),
                     _column([_text(str(count), 6, isSubtle=True, wrap=False)] if count is not None else [])],
                    spacing="Medium", separator=True)


def _has_icon(node) -> bool:
    if isinstance(node, dict):
        return node.get("type") == "Icon" or any(_has_icon(value) for value in node.values())
    return isinstance(node, list) and any(_has_icon(value) for value in node)


def card(body: list) -> dict:
    return {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.5" if _has_icon(body) else "1.2",    # the Icon element needs 1.5
        "body": body,
        "msteams": {"width": "Full"},
    }


def message(adaptive_card: dict) -> dict:
    """Wrap a card in the envelope Workflows expects. Shrinks it if it's too big."""
    payload = {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": adaptive_card}]}
    if len(json.dumps(payload)) > MAX_CARD_BYTES:
        # drop blocks from the end until it fits, and say so
        body = adaptive_card["body"]
        while len(body) > 1 and len(json.dumps(payload)) > MAX_CARD_BYTES - 200:
            body.pop()
        body.append(_text("(Details were too long for a Teams message and were cut.)", isSubtle=True))
    return payload


def _engine(rca: dict) -> str:
    """Engine label for the cards. Doesn't name the provider or model on purpose (see
    boundaries.py), the full value is still in the API response and the log."""
    by = str(rca.get("generated_by") or "?")
    label = "AI model" if by.startswith("llm:") else "built-in rules" if by == "heuristic" else by
    if rca.get("from_memory"):
        when = timefmt.fmt(rca.get("remembered_at"))
        label += f", remembered {when}" if when else ", remembered"
    return label


# --- incidents ---

def alert_card(incident: dict, rca: dict | None, reminder: bool = False) -> dict:
    """Alert for a new incident, or a reminder. Carries the RCA summary if we have one."""
    sev = (rca or {}).get("severity", "SEV2")
    title = (rca or {}).get("title") or f"{incident['reason']} in {incident['workload']}"
    body = [
        _banner(title, "History" if reminder else "Alert", sev, "Still failing" if reminder else "New incident", sev),
        _facts([
            ("Namespace", incident.get("namespace") or "(cluster)"),
            ("Workload", incident.get("workload")),
            ("Problem", incident.get("reason")),
            ("Pods", ", ".join(incident.get("pods") or [])),
            ("Detail", incident.get("detail")),
        ]),
    ]
    if rca and not reminder:
        body += [
            _heading("Root cause", "Search"),
            _text(rca.get("root_cause"), 1200),
            _heading("What to do", "Wrench"),
            _bullets(rca.get("resolution")),
            _text(f"Confidence: {rca.get('confidence', '?')} · engine: {_engine(rca)}", 200, isSubtle=True, size="Small"),
        ]
    if incident.get("pod") and not boundaries.is_protected(incident.get("namespace")):  # would be refused anyway
        body.append(_text(f"Ask in Teams: @kubesupport rca {incident['namespace']}/{incident['pod']}",
                          300, isSubtle=True, size="Small"))
    return card(body)


def resolved_card(incident: dict, minutes_open: int) -> dict:
    return card([
        _banner(f"Resolved: {incident['reason']} in {incident['workload']}", "CheckmarkCircle", "SEV4",
                f"Open for about {minutes_open} min", "RESOLVED"),
        _facts([("Namespace", incident.get("namespace") or "(cluster)"), ("Workload", incident.get("workload"))]),
    ])


def startup_card(incidents: list) -> dict:
    if not incidents:
        return card([_banner("kubesupport started - no open incidents", "Rocket", "SEV4", "Watching the cluster")])
    lines = [f"{i.get('namespace') or '(cluster)'} - {i['workload']} - {i['reason']}" for i in incidents[:15]]
    if len(incidents) > 15:
        lines.append(f"... and {len(incidents) - 15} more")
    return card([
        _banner(f"kubesupport started - {len(incidents)} ongoing incident(s)", "Rocket", "SEV3"),
        _text("These were already failing; you'll get alerts for new ones and a notice when these resolve.",
              300, isSubtle=True),
        _bullets(lines, limit_items=16, limit_chars=200),
    ])


def rca_card(rca: dict, asked_by: str | None = None, question: str | None = None) -> dict:
    sev = rca.get("severity", "SEV3")
    body = [_banner(rca.get("title", "Root cause analysis"), "DocumentSearch", sev,
                    f"Root cause analysis · confidence {rca.get('confidence', '?')}", sev)]
    if asked_by or question:
        body.append(_text(f"Asked by {asked_by or 'someone'}: {question or ''}", 400, isSubtle=True))
    body += [
        _text(rca.get("stakeholder_summary") or rca.get("summary"), 1000),
        _heading("Root cause", "Search"),
        _text(rca.get("root_cause"), 1500),
        _heading("What to do", "Wrench"),
        _bullets(rca.get("resolution")),
        _heading("Prevention", "ShieldCheckmark"),
        _bullets(rca.get("prevention"), limit_items=3),
    ]
    evidence = rca.get("evidence") or []
    if evidence:
        body.append(_heading("Evidence", "Code"))
        for e in evidence[:3]:
            body.append(_text(f"{e.get('source')}:\n{_t(e.get('excerpt'), 600)}", 700, fontType="Monospace",
                              size="Small"))
    body.append(_text(f"Engine: {_engine(rca)}", 200, isSubtle=True, size="Small"))
    return card(body)


def test_card() -> dict:
    return card([
        _banner("Test alert from kubesupport", "Beaker", "SEV4", "If you can read this, Teams alerts work.", "TEST"),
        _text("Real alerts look like this, with the namespace, workload, problem, root cause and fix steps."),
    ])


# --- questions ---

def restricted_card(event: dict) -> dict:
    """Card for the admins: who asked about kubesupport itself, what, and why it was refused.
    event comes from boundaries.record."""
    question = (event.get("question") or "(empty)").replace("](", "] (")  # break markdown links
    body = [
        _banner("Restricted question refused", "ShieldError", "SEV2",
                "Someone asked kubesupport about itself and was told they are not authorised", "SECURITY"),
        _facts([
            ("Asked by", event.get("user")),
            ("User ID", event.get("user_id")),
            ("When", timefmt.fmt(event.get("time"))),
            ("Why", event.get("reason")),
            ("Stopped by", event.get("stopped_by")),
        ]),
        _heading("Question", "QuestionCircle"),
        _text(question, 700),
    ]
    if event.get("last_card_this_hour"):
        body.append(_text(f"That was card {boundaries.MAX_CARDS_PER_HOUR} within an hour. Further refusals in this hour "
                          "are only logged and kept in the list (GET /security/restricted).", 300, isSubtle=True))
    return card(body)


_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)[\s#]*$")
_OFFER = re.compile(r"^(if you(?:'d| would)? (?:want|like|need)|let me know|would you like|i can also|feel free)", re.I)


def tidy_answer(text: str) -> str:
    """Clean up an AI answer for the card: headings become bold lines (Teams draws "# x" as a
    huge title), a trailing "If you want ..." offer is dropped and blank lines are collapsed.
    Tables and code blocks are left alone."""
    lines, in_code = [], False
    for line in (text or "").strip().splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
        heading = None if in_code else _HEADING.match(line)
        if heading:
            line = f"**{heading.group(1).strip().strip('*').strip()}**"
        if line.strip() or (lines and lines[-1].strip()):  # max one blank line in a row
            lines.append(line.rstrip())
    paragraphs = "\n".join(lines).strip().split("\n\n")
    last = paragraphs[-1].strip()
    if len(paragraphs) > 1 and _OFFER.match(last) and "|" not in last and "```" not in last and len(last.split()) <= 40:
        paragraphs.pop()
    return "\n\n".join(paragraphs).strip()


def answer_card(question: str, asked_by: str | None, answer: str) -> dict:
    return card([
        _banner("kubesupport answer", "Chat", None, f"Asked by {asked_by or 'someone'}"),
        _text(f"> {question}", 400, isSubtle=True),
        _text(tidy_answer(answer), 12000),
    ])


# --- cluster activity ---

def _duration(seconds: float) -> str:
    minutes, rest = divmod(int(round(seconds)), 60)
    if not minutes:
        return f"{rest} s"
    return f"{minutes} min" + (f" {rest} s" if rest else "")


def _activity_row(row: dict) -> dict:
    """One action: what happened on the first line; time, who and namespace under it."""
    icon, colour = SEVERITY_LOOK.get(row.get("severity"), SEVERITY_LOOK["info"])
    under = " · ".join(x for x in (row.get("when"), row.get("meta")) if x)
    lines = [_text(row["title"], 400)]
    if under:
        lines.append(_text(under, 400, size="Small", isSubtle=True, spacing="None"))
    return _columns([_column([_icon(icon, colour, "xSmall", fallback=_dot(colour))]), _column(lines, width="stretch")],
                    spacing="Small")


def _tiles(tiles: list) -> list[dict]:
    """The summary numbers as tiles, TILES_PER_ROW in a row. Short rows are padded so tiles keep one width."""
    look = {"showBorder": True, "roundedCorners": True} if _rich() else {}
    rows = []
    for i in range(0, len(tiles), TILES_PER_ROW):
        columns = [{"type": "Column", "width": "stretch", "style": "emphasis", **look, "items": [
            _text(str(value), 12, size="ExtraLarge", weight="Bolder", horizontalAlignment="Center"),
            _text(label, 40, size="Small", isSubtle=True, horizontalAlignment="Center", spacing="None")]}
            for label, value in tiles[i:i + TILES_PER_ROW]]
        columns += [{"type": "Column", "width": "stretch", "items": []}] * (TILES_PER_ROW - len(columns))
        rows.append({"type": "ColumnSet", "columns": columns, "spacing": "Small"})
    return rows


def activity_card(sections: list, total: int, more: int, severity: str, start: float, end: float,
                  summary: dict) -> dict:
    """The "Cluster activity" card.
    sections: [{"key", "title", "rows": [{"severity", "when", "title", "meta"}, ...]}, ...] in display order
    summary:  {"tiles": [(label, number), ...], "severity": {"critical": n, "warning": n, "info": n}}
    start and end are epoch seconds. The banner takes the colour of the worst severity on the card.
    A row costs about 600 bytes, so a busy card can pass Teams' message limit: rows are then
    taken off, least severe first, and counted in the "... and N more" line. The summary stays."""
    sections = [dict(section, rows=list(section["rows"])) for section in sections]
    while True:
        built = _activity_card(sections, total, more, severity, start, end, summary)
        if len(json.dumps(built)) <= MAX_CARD_BYTES - 500:
            return built
        for level in ("info", "warning", "critical"):
            holders = [s for s in sections if any(r.get("severity") == level for r in s["rows"])]
            if holders:
                rows = max(holders, key=lambda s: len(s["rows"]))["rows"]
                rows.pop(max(i for i, r in enumerate(rows) if r.get("severity") == level))
                more += 1
                break
        else:
            return built    # no rows left to take off
        sections = [s for s in sections if s["rows"]]


def _activity_card(sections: list, total: int, more: int, severity: str, start: float, end: float,
                   summary: dict) -> dict:
    begin, finish = timefmt.stamp(start), timefmt.stamp(end)
    if begin[:10] == finish[:10]:
        finish = finish[11:]    # same day: don't repeat the date
    body = [
        _banner("Cluster activity", "ClipboardTaskList", ACTIVITY_SEV.get(severity, "SEV3"),
                f"{total} event" + ("" if total == 1 else "s"), str(severity).upper()),
        _columns([_column([_icon("Clock", "Accent")], verticalContentAlignment="Center"),
                  _column(_labelled("Time Window", f"{begin} → {finish}"), width="stretch"),
                  _column([_icon("Timer", "Accent")], verticalContentAlignment="Center"),
                  _column(_labelled("Duration", _duration(end - start)))], spacing="Medium"),
    ]
    for section in sections:
        body.append(_heading(section["title"], SECTION_ICONS.get(section["key"], "Circle"), len(section["rows"])))
        body += [_activity_row(row) for row in section["rows"]]
    if more:
        body.append(_text(f"... and {more} more. Ask in Teams: @kubesupport activity", 200, isSubtle=True, size="Small"))
    body.append(_text("Summary", 20, weight="Bolder", spacing="Medium", separator=True))
    body += _tiles(summary.get("tiles") or [])
    legend = []
    for name, lines in (summary.get("severity") or {}).items():
        mark, tint = SEVERITY_LOOK.get(name, SEVERITY_LOOK["info"])
        legend += [_column([_icon(mark, tint, "xSmall", fallback=_dot(tint))], verticalContentAlignment="Center"),
                   _column([_text(f"{lines} {name}", 30, size="Small", isSubtle=True, wrap=False)], spacing="Small")]
    if legend:
        body.append(_columns(legend, spacing="Small"))
    return card(body)
