"""Adaptive Cards for Teams.

Posted to Workflows webhooks, which want a message with Adaptive Card attachments.
Schema 1.2 works on every Teams client. Text gets truncated so a card stays under
Teams' ~28 KB limit.

The activity card uses Teams' Fluent icons (the Icon element, schema 1.5) unless
CARD_STYLE is "plain". Every icon carries a fallback, so a client that doesn't know the
element shows a coloured dot or nothing in its place.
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


def _cluster_prefix() -> str:
    return f"[{CLUSTER_NAME}] " if CLUSTER_NAME else ""


def card(body: list, version: str = "1.2") -> dict:
    return {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": version,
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


def _header(title: str, severity: str | None, subtitle: str | None = None) -> dict:
    items = [_text(f"{_cluster_prefix()}{title}", 300, weight="Bolder", size="Medium",
                   color=SEV_COLOR.get(severity or "", "Default"))]
    if subtitle:
        items.append(_text(subtitle, 300, isSubtle=True, spacing="None"))
    return {"type": "Container", "style": SEV_STYLE.get(severity or "", "emphasis"), "items": items}


def _engine(rca: dict) -> str:
    """Engine label for the cards. Doesn't name the provider or model on purpose (see
    boundaries.py), the full value is still in the API response and the log."""
    by = str(rca.get("generated_by") or "?")
    return "AI model" if by.startswith("llm:") else "built-in rules" if by == "heuristic" else by


def alert_card(incident: dict, rca: dict | None, reminder: bool = False) -> dict:
    """Alert for a new incident, or a reminder. Carries the RCA summary if we have one."""
    sev = (rca or {}).get("severity", "SEV2")
    kind = "Still failing" if reminder else "New incident"
    title = (rca or {}).get("title") or f"{incident['reason']} in {incident['workload']}"
    body = [
        _header(title, sev, f"{kind} - {sev}"),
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
            _text("Root cause", weight="Bolder", spacing="Medium"),
            _text(rca.get("root_cause"), 1200),
            _text("What to do", weight="Bolder", spacing="Medium"),
            _bullets(rca.get("resolution")),
            _text(f"Confidence: {rca.get('confidence', '?')} - engine: {_engine(rca)}",
                  200, isSubtle=True, size="Small"),
        ]
    if incident.get("pod") and not boundaries.is_protected(incident.get("namespace")):  # would be refused anyway
        body.append(_text(f"Ask in Teams: @kubesupport rca {incident['namespace']}/{incident['pod']}",
                          300, isSubtle=True, size="Small"))
    return card(body)


def resolved_card(incident: dict, minutes_open: int) -> dict:
    return card([
        _header(f"Resolved: {incident['reason']} in {incident['workload']}", "SEV4",
                f"Open for about {minutes_open} min"),
        _facts([("Namespace", incident.get("namespace") or "(cluster)"), ("Workload", incident.get("workload"))]),
    ])


def startup_card(incidents: list) -> dict:
    if not incidents:
        return card([_header("kubesupport started - no open incidents", "SEV4")])
    lines = [f"{i.get('namespace') or '(cluster)'} - {i['workload']} - {i['reason']}" for i in incidents[:15]]
    if len(incidents) > 15:
        lines.append(f"... and {len(incidents) - 15} more")
    return card([
        _header(f"kubesupport started - {len(incidents)} ongoing incident(s)", "SEV3",
                "These were already failing; you'll get alerts for new ones and a notice when these resolve."),
        _bullets(lines, limit_items=16, limit_chars=200),
    ])


def rca_card(rca: dict, asked_by: str | None = None, question: str | None = None) -> dict:
    sev = rca.get("severity", "SEV3")
    body = [_header(rca.get("title", "Root cause analysis"), sev, f"{sev} - confidence {rca.get('confidence', '?')}")]
    if asked_by or question:
        body.append(_text(f"Asked by {asked_by or 'someone'}: {question or ''}", 400, isSubtle=True))
    body += [
        _text(rca.get("stakeholder_summary") or rca.get("summary"), 1000),
        _text("Root cause", weight="Bolder", spacing="Medium"),
        _text(rca.get("root_cause"), 1500),
        _text("What to do", weight="Bolder", spacing="Medium"),
        _bullets(rca.get("resolution")),
        _text("Prevention", weight="Bolder", spacing="Medium"),
        _bullets(rca.get("prevention"), limit_items=3),
    ]
    evidence = rca.get("evidence") or []
    if evidence:
        body.append(_text("Evidence", weight="Bolder", spacing="Medium"))
        for e in evidence[:3]:
            body.append(_text(f"{e.get('source')}:\n{_t(e.get('excerpt'), 600)}", 700, fontType="Monospace",
                              size="Small"))
    body.append(_text(f"Engine: {_engine(rca)}", 200, isSubtle=True, size="Small"))
    return card(body)


def restricted_card(event: dict) -> dict:
    """Card for the admins: who asked about kubesupport itself, what, and why it was refused.
    event comes from boundaries.record."""
    question = (event.get("question") or "(empty)").replace("](", "] (")  # break markdown links
    body = [
        _header("Restricted question refused", "SEV2",
                "Someone asked kubesupport about itself and was told they are not authorised"),
        _facts([
            ("Asked by", event.get("user")),
            ("User ID", event.get("user_id")),
            ("When", timefmt.fmt(event.get("time"))),
            ("Why", event.get("reason")),
            ("Stopped by", event.get("stopped_by")),
        ]),
        _text("Question", weight="Bolder", spacing="Medium"),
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
        _header("kubesupport answer", None, f"Asked by {asked_by or 'someone'}"),
        _text(f"> {question}", 400, isSubtle=True),
        _text(tidy_answer(answer), 12000),
    ])


def _duration(seconds: float) -> str:
    minutes, rest = divmod(int(round(seconds)), 60)
    if not minutes:
        return f"{rest} s"
    return f"{minutes} min" + (f" {rest} s" if rest else "")


# Fluent icon names (https://github.com/microsoft/fluentui-system-icons). All of these exist in the catalog.
SEVERITY_LOOK = {"critical": ("ErrorCircle", "Attention"), "warning": ("Warning", "Warning"), "info": ("Info", "Accent")}
SECTION_ICONS = {"access": "Key", "console": "Desktop", "security": "ShieldLock", "workload": "Cube",
                 "runtime": "Pulse", "config": "Settings", "api": "PlugConnected", "admin": "Wrench"}
TILES_PER_ROW = 3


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
    icon, colour = SEVERITY_LOOK.get(severity, SEVERITY_LOOK["info"])
    begin, finish = timefmt.stamp(start), timefmt.stamp(end)
    if begin[:10] == finish[:10]:
        finish = finish[11:]    # same day: don't repeat the date
    events = f"{total} event" + ("" if total == 1 else "s")
    body = [
        {"type": "Container", "style": {"critical": "attention", "warning": "warning"}.get(severity, "accent"),
         "bleed": True, "items": [_columns([
             _column([_icon("ClipboardTaskList", colour, "Large")], verticalContentAlignment="Center"),
             _column([_text("Cluster activity", 60, weight="Bolder", size="Large", color=colour),
                      _text(" · ".join(x for x in (CLUSTER_NAME, events) if x), 120, isSubtle=True, spacing="None")],
                     width="stretch"),
             _column([_text(str(severity).upper(), 20, weight="Bolder", size="Small", color=colour, wrap=False)],
                     verticalContentAlignment="Center")])]},
        _columns([_column([_icon("Clock", "Accent")], verticalContentAlignment="Center"),
                  _column(_labelled("Time Window", f"{begin} → {finish}"), width="stretch"),
                  _column([_icon("Timer", "Accent")], verticalContentAlignment="Center"),
                  _column(_labelled("Duration", _duration(end - start)))], spacing="Medium"),
    ]
    for section in sections:
        body.append(_columns([
            _column([_icon(SECTION_ICONS.get(section["key"], "Circle"), "Accent")], verticalContentAlignment="Center"),
            _column([_text(section["title"], 80, weight="Bolder")], width="stretch"),
            _column([_text(str(len(section["rows"])), 6, isSubtle=True, wrap=False)])],
            spacing="Medium", separator=True))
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
    return card(body, version="1.5" if _rich() else "1.2")


def test_card() -> dict:
    return card([
        _header("Test alert from kubesupport", "SEV4", "If you can read this, Teams alerts work."),
        _text("Real alerts look like this, with the namespace, workload, problem, root cause and fix steps."),
    ])
