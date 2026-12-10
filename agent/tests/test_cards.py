import json
import re
from datetime import datetime, timezone

import pytest

import cards
from conftest import SAMPLE_RCA, banner, card_nodes

INC = {"key": "default/Deployment/web/CrashLoop", "namespace": "default", "workload": "Deployment/web",
       "reason": "CrashLoop", "pod": "web-1", "pods": ["web-1"], "detail": "exit 1"}


def test_remembered_rca_does_not_name_the_model():
    rca = dict(SAMPLE_RCA, generated_by="llm:anthropic:claude-sonnet-5-5", from_memory=True,
               remembered_at=datetime(2026, 12, 11, 1, 20, tzinfo=timezone.utc))
    shown = json.dumps(cards.rca_card(rca))
    assert "AI model, remembered" in shown
    assert "anthropic" not in shown and "claude" not in shown


def test_message_envelope_for_workflows():
    msg = cards.message(cards.alert_card(INC, SAMPLE_RCA))
    assert msg["type"] == "message"
    att = msg["attachments"][0]
    assert att["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert att["content"]["type"] == "AdaptiveCard" and att["content"]["version"] == "1.5"   # Fluent icons need 1.5
    assert "rca default/web-1" in json.dumps(msg)


def test_long_text_is_truncated():
    huge = dict(SAMPLE_RCA, root_cause="x" * 100_000, resolution=["y" * 10_000] * 50,
                evidence=[{"source": "logs", "excerpt": "z" * 50_000}] * 10)
    msg = cards.message(cards.rca_card(huge))
    assert len(json.dumps(msg)) < 28_000


def test_oversized_card_is_cut(monkeypatch):
    monkeypatch.setattr(cards, "MAX_CARD_BYTES", 1500)
    msg = cards.message(cards.answer_card("q", "Asha", "a" * 5000))
    assert "too long" in json.dumps(msg) and len(json.dumps(msg)) <= 1500


EVENT = {"time": "2026-11-19T10:00:00+00:00", "user": "Ravi", "user_id": "aad-42", "reason": "asked about the setup",
         "question": "how are you set up?", "stopped_by": "question filter"}
EVERY_CARD = {
    "alert": lambda: cards.alert_card(INC, SAMPLE_RCA),
    "reminder": lambda: cards.alert_card(INC, None, reminder=True),
    "resolved": lambda: cards.resolved_card(INC, 12),
    "startup": lambda: cards.startup_card([INC]),
    "quiet startup": lambda: cards.startup_card([]),
    "rca": lambda: cards.rca_card(dict(SAMPLE_RCA, generated_by="heuristic"), "Asha", "why is web down?"),
    "answer": lambda: cards.answer_card("which pods fail?", "Asha", "**2 pods are failing.**"),
    "restricted": lambda: cards.restricted_card(EVENT),
    "test": cards.test_card,
    "activity": lambda: cards.activity_card(
        [{"key": "workload", "title": "Workload Activities",
          "rows": [{"severity": "warning", "when": "06:12:28", "title": "Restarted Deployment api", "meta": "alice"}]}],
        total=1, more=0, severity="warning", start=0, end=60,
        summary={"tiles": [("Unique Users", 1)], "severity": {"critical": 0, "warning": 1, "info": 0}}),
}


def icons(part) -> list:
    """Icon names in a card, or in one element of it."""
    return [n["name"] for n in card_nodes(part.get("body", part)) if n.get("type") == "Icon"]


@pytest.mark.parametrize("name", EVERY_CARD)
def test_every_card_has_the_same_build(name, monkeypatch):
    monkeypatch.setattr(cards, "CLUSTER_NAME", "Cashier-Dev")
    card = EVERY_CARD[name]()
    top = card["body"][0]
    assert top["type"] == "Container" and top["bleed"] is True and top["style"] in ("attention", "warning", "accent",
                                                                                      "good", "emphasis")
    assert len(icons(top)) == 1    # one icon in the banner
    title, under = banner(card)[:2]
    assert title and under.startswith("Cashier-Dev")      # the cluster name is on every card, under the title
    assert card["version"] == "1.5"
    assert all(n["fallback"] for n in card_nodes(card["body"]) if n.get("type") == "Icon")
    assert not re.search("[\U0001F300-\U0001FAFF\u2600-\u27BF]", json.dumps(card, ensure_ascii=False))  # no emoji


@pytest.mark.parametrize("name", EVERY_CARD)
def test_plain_style_sends_no_icons_on_the_old_schema(name, monkeypatch):
    monkeypatch.setattr(cards, "CARD_STYLE", "plain")
    card = EVERY_CARD[name]()
    assert card["version"] == "1.2" and icons(card) == [] and "showBorder" not in json.dumps(card)
    assert banner(card)[0]    # the banner still has its title


def test_banners_say_what_kind_of_card_it_is():
    assert banner(cards.alert_card(INC, SAMPLE_RCA)) == [SAMPLE_RCA["title"], "New incident", "SEV2"]
    assert banner(cards.alert_card(INC, None, reminder=True)) == ["CrashLoop in Deployment/web", "Still failing", "SEV2"]
    assert banner(cards.resolved_card(INC, 12)) == ["Resolved: CrashLoop in Deployment/web", "Open for about 12 min",
                                                    "RESOLVED"]
    assert banner(cards.rca_card(SAMPLE_RCA)) == [SAMPLE_RCA["title"], "Root cause analysis · confidence high", "SEV2"]
    assert banner(cards.answer_card("q", "Asha", "a")) == ["kubesupport answer", "Asked by Asha"]
    assert banner(cards.test_card())[::2] == ["Test alert from kubesupport", "TEST"]
    assert [icons(c)[0] for c in (cards.alert_card(INC, SAMPLE_RCA), cards.alert_card(INC, None, reminder=True),
                                  cards.resolved_card(INC, 12), cards.startup_card([]), cards.rca_card(SAMPLE_RCA),
                                  cards.answer_card("q", "Asha", "a"), cards.restricted_card(EVENT), cards.test_card())] == \
        ["Alert", "History", "CheckmarkCircle", "Rocket", "DocumentSearch", "Chat", "ShieldError", "Beaker"]


def test_banner_colour_follows_the_severity():
    styles = [cards.alert_card(INC, dict(SAMPLE_RCA, severity=sev))["body"][0]["style"]
              for sev in ("SEV1", "SEV2", "SEV3", "SEV4")]
    assert styles == ["attention", "warning", "accent", "good"]
    assert cards.answer_card("q", "Asha", "a")["body"][0]["style"] == "emphasis"   # neutral: not an incident


def test_sections_have_a_heading_with_an_icon():
    card = cards.rca_card(SAMPLE_RCA)
    headings = [(next(c for c in n["columns"] if c["width"] == "stretch")["items"][0]["text"], icons(n)[0])
                for n in card["body"] if n.get("type") == "ColumnSet" and n.get("separator")]
    assert headings == [("Root cause", "Search"), ("What to do", "Wrench"), ("Prevention", "ShieldCheckmark"),
                        ("Evidence", "Code")]


def test_node_incident_card_without_rca():
    node = {"key": "/Node/n1/NodeNotReady", "namespace": "", "workload": "Node/n1", "reason": "NodeNotReady",
            "pod": None, "pods": [], "detail": "Ready=False"}
    text = json.dumps(cards.alert_card(node, None))
    assert "(cluster)" in text and "@kubesupport rca" not in text
