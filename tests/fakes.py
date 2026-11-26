"""Test doubles: a scripted LLM and fake exchange clients, so tests never touch the network."""

from __future__ import annotations

import json
import re
import zlib
from collections import Counter
from pathlib import Path

from concall.ingest.bse import BSEClient
from concall.ingest.nse import NSEClient

FIX = Path(__file__).parent / "fixtures"

# fake "meaning": words in a group land on the same vector slot
SYNONYMS = {
    "countryside": "rural", "village": "rural", "villages": "rural", "rural": "rural",
    "consumption": "demand", "offtake": "demand", "demand": "demand", "buying": "demand",
    "weak": "weak", "soft": "weak", "sluggish": "weak", "slow": "weak",
}


class FakeLLM:
    """Stands in for Gemini. It also lies on purpose (made-up quotes and numbers) so tests can
    check that the grounding code throws those away."""

    def __init__(self, audio_text: str | None = None):
        self.calls = 0
        self.models_used: Counter = Counter()
        self.prompts: list[tuple[str, str]] = []
        self.audio_text = audio_text
        self.embed_calls = 0

    def generate_json(self, prompt, schema, *, system, stage="map", max_output_tokens=None):
        self.calls += 1
        self.models_used[f"fake-{stage}"] += 1
        self.prompts.append((stage, prompt))
        if "Category:" in prompt and stage == "map":
            return {"facts": [{"claim": "merged", "refs": re.findall(r"^(F\d{3})", prompt, re.M)}]}
        if stage == "map":
            return self._map(prompt)
        if "PASSAGES:" in prompt:
            return self._ask(prompt)
        if "PREVIOUS CALL" in prompt:
            return self._compare(prompt)
        return self._reduce(prompt)

    def embed(self, texts, task="RETRIEVAL_DOCUMENT", dims=768):
        self.embed_calls += 1
        vectors = []
        for text in texts:
            v = [0.0] * 64
            for w in re.findall(r"[a-z]+", text.lower()):
                if len(w) > 3:
                    v[zlib.crc32(SYNONYMS.get(w, w).encode()) % 64] += 1.0
            vectors.append(v)
        return "fake-embedding", vectors

    def transcribe_audio(self, data, mime_type, name=""):
        self.calls += 1
        return self.audio_text or ""

    # --- map ---

    @staticmethod
    def _sentence(text: str, pattern: str) -> tuple[re.Match | None, str]:
        flat = " ".join(text.split())
        m = re.search(pattern, flat)
        if not m:
            return None, ""
        start = flat.rfind(". ", 0, m.start()) + 2 if flat.rfind(". ", 0, m.start()) != -1 else 0
        start = max(start, flat.rfind(": ", 0, m.start()) + 2)
        end = flat.find(". ", m.end())
        return m, flat[start: end + 1 if end != -1 else len(flat)].strip()

    def _map(self, prompt: str) -> dict:
        text = prompt.split("<excerpt>", 1)[1].split("</excerpt>", 1)[0]
        text = re.sub(r"\[CONTEXT\].*?\[/CONTEXT\]", "", text, flags=re.S)
        out = {k: [] for k in ("commentary", "guidance", "segments", "metrics", "qa", "risks", "tone_signals")}

        m, sent = self._sentence(text, r"stood at (Rs\. [\d,]+ crore), a growth of ([\d.]+%)")
        if m:
            out["metrics"].append({"metric": "Revenue from operations", "value": m.group(1),
                                   "change": f"+{m.group(2)} YoY", "speaker": "Arjun Rao", "evidence": sent})
            out["commentary"].append({"claim": "Revenue grew 25% on a new government contract.",
                                      "evidence": "revenue grew twenty five percent because of a large new government contract win"})
        m, sent = self._sentence(text, r"Demand in our industrial business remained robust")
        if m:
            out["commentary"].append({"claim": "Demand in the industrial business remained robust on capacity additions.",
                                      "evidence": sent, "speaker": "Arjun Rao"})
        m, sent = self._sentence(text, r"order book at the end of the quarter was (Rs\. [\d,]+ crore)")
        if m:
            out["metrics"].append({"metric": "Order book", "value": m.group(1), "evidence": sent})
        m, sent = self._sentence(text, r"Industrial Automation segment grew 15%")
        if m:
            out["segments"].append({"segment": "Industrial Automation", "claim": "Grew 15% YoY; 62% of revenue.",
                                    "evidence": sent})
        m, sent = self._sentence(text, r"Consumer Appliances segment, however, declined 3%")
        if m:
            out["segments"].append({"segment": "Consumer Appliances",
                                    "claim": "Declined 3% on weak rural demand and an extended monsoon.", "evidence": sent})
        m, sent = self._sentence(text, r"revenue growth of (\d+% to \d+%) for the full year FY27")
        if m:
            out["guidance"].append({"claim": f"Management expects revenue growth of {m.group(1)} for FY27.",
                                    "metric": "Revenue growth", "target": m.group(1), "timeframe": "FY27", "evidence": sent})
        m, sent = self._sentence(text, r"we remain confident about the second half")
        if m:
            out["tone_signals"].append({"signal": "Confident about the second half", "polarity": "confident",
                                        "evidence": sent})
        m, sent = self._sentence(text, r"EBITDA margin was ([\d.]+%), an improvement of (\d+) basis points")
        if m:
            out["metrics"].append({"metric": "EBITDA margin", "value": m.group(1), "change": f"+{m.group(2)} bps YoY",
                                   "evidence": sent})
            out["metrics"].append({"metric": "EBITDA margin", "value": "21.5%", "evidence": sent})  # wrong number
        if "The first question is from the line of Rahul Jain" in " ".join(text.split()):
            _, q = self._sentence(text, r"When do you expect the decline to reverse")
            _, a = self._sentence(text, r"We expect the consumer segment to return to growth")
            out["qa"].append({"question": "When will the consumer segment decline reverse?",
                              "answer": "Early recovery; growth expected next quarter.", "asked_by": "Rahul Jain",
                              "firm": "Dolat Capital", "question_evidence": q, "answer_evidence": a})
        m, sent = self._sentence(text, r"The main risks are a slowdown in global electronics demand")
        if m:
            out["risks"].append({"claim": "Slowdown in global electronics demand, commodity volatility and slow rural recovery.",
                                 "evidence": sent})
        return out

    # --- reduce / ask / compare ---

    def _reduce(self, prompt: str) -> dict:
        facts = re.findall(r"^((?:F|C)\d{3}) \[(\w+)\] (.+?)(?: - speaker:| - quote:)", prompt, re.M)
        by_cat: dict[str, list[tuple[str, str]]] = {}
        for fid, cat, body in facts:
            by_cat.setdefault(cat, []).append((fid, body))
        first = facts[0][0] if facts else "F001"
        metrics = []
        for fid, body in by_cat.get("metric", []):
            name, _, value = body.partition(":")
            metrics.append({"metric": name.strip(), "value": value.split("(")[0].strip(), "refs": [fid]})
        lead = (by_cat.get("metric", []) + by_cat.get("guidance", []))[:3]
        return {
            "tldr": [{"text": b.split("(")[0].strip(), "refs": [f]} for f, b in lead]
                    + [{"text": "Revenue is set to double to Rs. 2,500 crore next year.", "refs": [first]}],
            "management_commentary": [{"text": b, "refs": [f]} for f, b in by_cat.get("commentary", [])]
                                     + [{"text": "Bogus item citing a fact that does not exist.", "refs": ["F999"]}],
            "guidance": [{"text": b.split("(")[0].strip(), "timeframe": "FY27", "refs": [f]}
                         for f, b in by_cat.get("guidance", [])],
            "segment_performance": [{"segment": "Industrial Automation" if "15%" in b else "Consumer Appliances",
                                     "notes": b.split("(")[0].strip(), "refs": [f]} for f, b in by_cat.get("segment", [])],
            "key_metrics": metrics,
            "notable_qa": [{"question": "When will the consumer segment decline reverse?",
                            "answer": "Early recovery; growth expected next quarter.", "refs": [f]}
                           for f, _ in by_cat.get("qa", [])],
            "risks": [{"text": b, "refs": [f]} for f, b in by_cat.get("risk", [])],
            "tone": {"label": "positive", "score": 0.55, "rationale": "Management sounded confident about the second half.",
                     "shift_in_qa": "Slightly more cautious on rural demand.",
                     "refs": [f for f, _ in by_cat.get("tone", [])][:1]},
        }

    def _ask(self, prompt: str) -> dict:
        m = re.search(r"^P1 \[[^\]]*\]: (.+)$", prompt, re.M)
        if not m:
            return {"answer": [], "insufficient": True}
        first_sentence = m.group(1).split(". ")[0].rstrip(".") + "."
        return {"answer": [
            {"text": f"Acme Widgets said: {first_sentence}", "refs": ["P1"]},
            {"text": "Revenue will triple to Rs. 9,999 crore.", "refs": ["P1"]},   # invented number
            {"text": "Something from a passage that was never shown.", "refs": ["P99"]},
        ], "insufficient": False}

    def _compare(self, prompt: str) -> dict:
        cur = re.search(r"^(C\d+) \[guidance\] (.+)$", prompt, re.M)
        prev = re.search(r"^(P\d+) \[guidance\] (.+)$", prompt, re.M)
        changes = []
        if cur and prev:
            changes.append({"kind": "raised", "topic": "Revenue guidance",
                            "text": f"Guidance moved: now '{cur.group(2).split(' (')[0]}' versus '{prev.group(2).split(' (')[0]}'.",
                            "current_refs": [cur.group(1)], "previous_refs": [prev.group(1)]})
            changes.append({"kind": "raised", "topic": "Margin", "text": "Margin guidance raised to 25%.",
                            "current_refs": [cur.group(1)], "previous_refs": []})
        return {"changes": changes}


class FakeNSE(NSEClient):
    def __init__(self, settings, rows=None, pdfs: dict[str, bytes] | None = None):
        super().__init__(settings)
        self.rows = rows if rows is not None else json.loads((FIX / "nse_announcements.json").read_text())
        self.pdfs = pdfs or {}
        self.calls: list[tuple] = []

    def announcements(self, from_date=None, to_date=None, symbol=None, index="equities"):
        self.calls.append(("announcements", from_date, to_date, symbol))
        return [r for r in self.rows if not symbol or r.get("symbol") == symbol]

    def xbrl_announcements(self, from_date, to_date, type_="analyst"):
        return []

    def download(self, url, expected_size=None):
        if url in self.pdfs:
            return self.pdfs[url]
        raise AssertionError(f"unexpected download {url}")


class FakeBSE(BSEClient):
    def __init__(self, settings, payload=None, pdfs: dict[str, bytes] | None = None):
        super().__init__(settings)
        self.payload = payload if payload is not None else json.loads((FIX / "bse_announcements.json").read_text())
        self.pdfs = pdfs or {}

    def announcements_page(self, page=1, from_date=None, to_date=None, scrip=None, category="-1", subcategory="-1"):
        rows = self.payload["Table"] if page == 1 else []
        if scrip:
            rows = [r for r in rows if str(r.get("SCRIP_CD")) == str(scrip)]
        return rows, len(rows)

    def download(self, url, expected_size=None):
        name = url.rsplit("/", 1)[-1]
        for k, v in self.pdfs.items():
            if k.endswith(name):
                return v
        raise AssertionError(f"unexpected download {url}")
