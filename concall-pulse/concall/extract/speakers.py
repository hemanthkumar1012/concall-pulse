"""Participants list and speaker turns.

A "Name: text" line only starts a new turn if the name is the moderator, a listed
participant, someone the moderator introduced, or a label that keeps coming back and
looks like a name. That keeps lines like "Revenue: up 12%" out.
"""

from __future__ import annotations

import re
from collections import Counter

from ..models import Participant, Turn

_HONORIFIC = re.compile(r"^(?:mr|mrs|ms|miss|dr|shri|smt|prof|sri|ca)\.?\s+", re.I)
_LABEL = re.compile(
    r"^(?P<label>(?:(?:Mr|Mrs|Ms|Dr|Shri|Smt|Prof)\.?\s+)?[A-Z][A-Za-z.'\-]*(?:\s+(?:[A-Z][A-Za-z.'\-]*|&|of|de|van|von|da|bin)){0,5})"
    r"(?:\s*[-,]\s*(?P<desig>[^:]{2,70}?))?\s*:\s*(?P<rest>.*)$"
)
_MODERATOR = {"moderator", "operator", "coordinator", "host", "conference operator"}
_STOP = {
    "note", "notes", "disclaimer", "sub", "subject", "ref", "reference", "date", "dated", "place",
    "participants", "management", "analysts", "analyst", "speakers", "attendees", "website", "email",
    "e-mail", "tel", "telephone", "fax", "cin", "regd", "registered office", "corporate office", "time",
    "venue", "duration", "agenda", "encl", "enclosure", "enclosures", "to", "from", "re", "safe harbour",
    "safe harbor", "revenue", "revenues", "ebitda", "pat", "total", "source", "question", "answer",
    "company participants", "management participants", "call participants", "moderators", "yours faithfully",
    "yours sincerely", "for", "kind attn", "kind attention", "dear sir", "dear madam", "q", "a",
    "disclosure", "forward looking statements", "highlights", "key highlights", "outlook", "summary",
    "chairman", "address", "phone", "mobile", "audio", "link", "transcript", "annexure", "symbol",
    "scrip code", "isin", "series", "company", "the company", "particulars", "details",
}
_INTRO = re.compile(
    r"(?:next|first|last|following|final)\s+question\s+(?:is\s+|comes\s+)?(?:from|is from)\s+"
    r"(?:the\s+line\s+of\s+)?(?P<name>(?:(?:Mr|Ms|Mrs|Dr)\.?\s+)?[A-Z][A-Za-z.'\-]*(?:\s+[A-Z][A-Za-z.'\-]*){0,3})"
    r"(?:\s+(?:from|of|with)\s+(?P<firm>[A-Z0-9][\w&.,'\-]*(?:\s+[A-Z0-9&][\w&.,'\-]*){0,6}))?",
)
_QA_START = re.compile(
    r"question[- ]and[- ]answer|question\s*&\s*answer|\bq\s*&\s*a\b|first question|open the (?:floor|line) for questions|"
    r"begin the question|questions? from the participants",
    re.I,
)
_PARTICIPANT_HEAD = re.compile(
    r"^\s*(?:company\s+|management\s+)?(?:participants?|management|speakers?|executives?|moderators?|analysts?)"
    r"(?:\s+(?:participants?|present|from\s+the\s+company))?\s*:?\s*$",
    re.I,
)


def name_key(name: str) -> str:
    s = _HONORIFIC.sub("", name.strip())
    s = re.sub(r"[^a-z ]", "", s.lower())
    return " ".join(s.split())


def pretty_name(name: str) -> str:
    s = _HONORIFIC.sub("", " ".join(name.split()))
    if s.isupper():
        s = " ".join(w.capitalize() if len(w) > 2 or "." not in w else w for w in s.split())
    return s.strip(" .,-")


def _same_person(a: str, b: str) -> bool:
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    wa, wb = ka.split(), kb.split()
    # "Salil Parekh" vs "S. Parekh" / "Parekh"
    if wa[-1] == wb[-1] and (len(wa) == 1 or len(wb) == 1 or wa[0][0] == wb[0][0]):
        return True
    return False


def parse_participants(head: str) -> tuple[list[Participant], list[Participant]]:
    """Parse the MANAGEMENT / ANALYSTS blocks on the first pages."""
    management: list[Participant] = []
    analysts: list[Participant] = []
    block: str | None = None
    for raw in head.splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower().rstrip(":")
        if _PARTICIPANT_HEAD.match(line):
            if "analyst" in low:
                block = "analyst"
            elif "moderator" in low:
                block = None
            else:
                block = "management"
            continue
        # "MANAGEMENT: MR. X - CEO" on a single line
        m = re.match(r"^(management|company participants|analysts?|participants)\s*:\s*(.+)$", line, re.I)
        if m:
            block = "analyst" if "analyst" in m.group(1).lower() else "management"
            line = m.group(2)
        if block is None:
            continue
        if _TRANSCRIPT_BODY.search(line) or len(line) > 160:
            block = None
            continue
        parts = re.split(r"\s+[-|]\s+|\s*[,–]\s+(?=[A-Z])", line, maxsplit=1)
        name = pretty_name(parts[0])
        if not re.match(r"^[A-Z][A-Za-z.'\- ]{2,60}$", name) or len(name.split()) > 6:
            continue
        rest = parts[1].strip(" -,") if len(parts) > 1 else None
        if block == "management":
            management.append(Participant(name=name, designation=rest))
        else:
            analysts.append(Participant(name=name, firm=rest))
    return _dedupe(management), _dedupe(analysts)


_TRANSCRIPT_BODY = re.compile(r"ladies and gentlemen|good (?:morning|afternoon|evening|day)|moderator\s*:", re.I)


def _dedupe(people: list[Participant]) -> list[Participant]:
    out: list[Participant] = []
    for p in people:
        if not any(_same_person(p.name, q.name) for q in out):
            out.append(p)
    return out


def _candidate(line: str) -> tuple[str, str | None, str] | None:
    m = _LABEL.match(line)
    if not m:
        return None
    label = " ".join(m.group("label").split())
    rest = m.group("rest") or ""
    return label, m.group("desig"), rest


def segment_turns(
    text: str,
    management: list[Participant] | None = None,
    analysts: list[Participant] | None = None,
) -> list[Turn]:
    management = list(management or [])
    analysts = list(analysts or [])
    lines = [x for x in text.split("\n") if x.strip()]
    # analysts introduced by the moderator are speakers even if they speak only once
    introduced = [pretty_name(m.group("name")) for m in _INTRO.finditer(text)]
    known = [p.name for p in management + analysts] + introduced

    counts: Counter[str] = Counter()
    for line in lines:
        c = _candidate(line)
        if c:
            counts[name_key(c[0])] += 1

    def accepted(label: str) -> bool:
        key = name_key(label)
        if not key or key in _STOP:
            return False
        if key in _MODERATOR:
            return True
        if any(_same_person(label, k) for k in known):
            return True
        words = key.split()
        if counts[key] >= 2 and 1 <= len(words) <= 5 and not any(ch.isdigit() for ch in label):
            return all(w[:1].isalpha() for w in words)
        return False

    raw_turns: list[tuple[str, str]] = []
    preamble: list[str] = []
    for line in lines:
        c = _candidate(line)
        if c and accepted(c[0]):
            raw_turns.append((c[0], c[2]))
        elif raw_turns:
            label, body = raw_turns[-1]
            raw_turns[-1] = (label, f"{body} {line}".strip())
        else:
            preamble.append(line)

    if not raw_turns:
        body = " ".join(preamble).strip()
        return [Turn(index=0, speaker="Transcript", role="unknown", text=body)] if body else []

    # resolve display names against the participant list
    def canonical(label: str) -> str:
        for name in known:
            if _same_person(label, name):
                return name
        if name_key(label) in _MODERATOR:
            return "Moderator"
        return pretty_name(label)

    turns: list[Turn] = []
    analyst_firms: dict[str, str | None] = {name_key(p.name): p.firm for p in analysts}
    qa_started = False
    for idx, (label, body) in enumerate(raw_turns):
        speaker = canonical(label)
        is_mod = speaker == "Moderator"
        if is_mod:
            for m in _INTRO.finditer(body):
                nm = pretty_name(m.group("name"))
                firm = (m.group("firm") or "").strip(" .,") or None
                if firm:
                    firm = re.split(r"\.\s|\s+please|\s+go ahead|\s+you may", firm, flags=re.I)[0].strip(" .,")
                if not any(_same_person(nm, k) for k in analyst_firms):
                    analyst_firms[name_key(nm)] = firm
        section = "qa" if qa_started else "opening"
        if is_mod and _QA_START.search(body):
            qa_started = True
        turns.append(Turn(index=idx, speaker=speaker, role="moderator" if is_mod else "unknown",
                          text=body.strip(), section=section))

    mgmt_names = [p.name for p in management]
    for t in turns:
        if t.role == "moderator":
            continue
        firm_match = next((k for k in analyst_firms if _same_person(t.speaker, k)), None)
        if firm_match is not None and not any(_same_person(t.speaker, m) for m in mgmt_names):
            t.role = "analyst"
            t.firm = analyst_firms[firm_match]
        elif any(_same_person(t.speaker, m) for m in mgmt_names) or t.section == "opening":
            t.role = "management"
        else:
            t.role = "management"  # answering in Q&A, not introduced as a questioner
    return turns
