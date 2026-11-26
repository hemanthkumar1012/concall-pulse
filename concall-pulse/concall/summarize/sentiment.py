"""Management tone: a simple lexicon score next to the LLM's view.

The lexicon only looks at management turns, handles basic negation ("not seeing any
slowdown") and is split into prepared remarks vs Q&A answers, because the gap between
the two often says more than the level. Final score = 0.7 * LLM + 0.3 * lexicon.
"""

from __future__ import annotations

import re

from ..models import Turn
from .schema import LexiconTone

POSITIVE = set("""
strong stronger strongest robust healthy growth grew grow growing improve improved improving improvement record
momentum confident confidence optimistic optimism outperform outperformed beat exceeded expansion expanded expand
gain gains gained resilient resilience accelerate accelerated accelerating upside opportunity opportunities
encouraging encouraged positive positively solid sustained sustainable leadership leading win wins won favourable
favorable tailwind tailwinds buoyant upbeat best highest efficient efficiencies profitable profitability recovery
recovered recovering surge surged double-digit milestone delivered deliver delighted pleased happy excellent
""".split())

NEGATIVE = set("""
weak weaker weakness decline declined declining decrease decreased drop dropped fall fell falling pressure pressures
pressured headwind headwinds slowdown slow slower slowing sluggish loss losses challenging challenge challenges
difficult difficulty concern concerns concerned uncertain uncertainty volatile volatility delay delayed delays
impairment stress stressed deteriorate deteriorated deterioration muted soft softness subdued adverse adversely
disappointing disappointed miss missed shortfall downturn contraction contracted erosion moderated moderation
risk risks lower lowest dip dipped attrition write-off slippage slippages default defaults inflationary disruption
""".split())

UNCERTAIN = set("""
may might could possibly perhaps uncertain uncertainty approximately roughly depend depends depending unclear
unpredictable assume assumption believe hopefully likely unlikely probable potential potentially tentative
""".split())

NEGATORS = {"not", "no", "never", "without", "hardly", "neither", "nor", "isn't", "aren't", "wasn't", "don't",
            "didn't", "won't", "cannot", "can't", "nothing", "barely"}

_WORD = re.compile(r"[a-z][a-z\-']*")


def score_text(text: str) -> tuple[float | None, int, int, int, int]:
    words = _WORD.findall(text.lower())
    pos = neg = unc = 0
    for i, w in enumerate(words):
        negated = any(x in NEGATORS for x in words[max(0, i - 3) : i])
        if w in POSITIVE:
            if negated:
                neg += 1
            else:
                pos += 1
        elif w in NEGATIVE:
            if negated:
                pos += 1
            else:
                neg += 1
        if w in UNCERTAIN:
            unc += 1
    score = (pos - neg) / (pos + neg) if (pos + neg) else None
    return score, pos, neg, unc, len(words)


def lexicon_tone(turns: list[Turn]) -> LexiconTone:
    mgmt = [t for t in turns if t.role == "management"]
    if not mgmt:
        mgmt = [t for t in turns if t.role != "moderator"]
    prepared = " ".join(t.text for t in mgmt if t.section == "opening")
    answers = " ".join(t.text for t in mgmt if t.section == "qa")
    allt = " ".join(t.text for t in mgmt)
    p_score, *_ = score_text(prepared) if prepared else (None,)
    a_score, *_ = score_text(answers) if answers else (None,)
    o_score, pos, neg, unc, n = score_text(allt) if allt else (None, 0, 0, 0, 0)
    return LexiconTone(
        prepared_remarks=round(p_score, 3) if p_score is not None else None,
        qa_answers=round(a_score, 3) if a_score is not None else None,
        overall=round(o_score, 3) if o_score is not None else None,
        hedging_per_1k_words=round(1000 * unc / n, 2) if n else None,
        positive_hits=pos,
        negative_hits=neg,
    )


def label_for(score: float) -> str:
    if score >= 0.5:
        return "very_positive"
    if score >= 0.15:
        return "positive"
    if score > -0.15:
        return "neutral"
    if score > -0.5:
        return "cautious"
    return "negative"


def blend(llm_score: float | None, lexicon_overall: float | None) -> float:
    if llm_score is None and lexicon_overall is None:
        return 0.0
    if llm_score is None:
        return round(float(lexicon_overall), 3)  # type: ignore[arg-type]
    if lexicon_overall is None:
        return round(float(llm_score), 3)
    return round(0.7 * float(llm_score) + 0.3 * float(lexicon_overall), 3)
