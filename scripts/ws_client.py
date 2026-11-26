"""Example downstream service: subscribe to the WebSocket feed and act on each summary.

    python scripts/ws_client.py                         # every summary
    python scripts/ws_client.py --companies INFY,LT     # only some companies
    python scripts/ws_client.py --url ws://host:8000/ws/summaries

It remembers the last sequence number it processed (in .ws_client_state.json) and
reconnects with ?since=<seq>, so it never misses a summary across restarts or
network drops, and it de-duplicates on `seq` (delivery is at-least-once).
As an example "action", it prints the TL;DR and flags cautious or negative tone.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import websockets

STATE = Path(".ws_client_state.json")


def load_seq() -> int:
    try:
        return int(json.loads(STATE.read_text())["last_seq"])
    except Exception:
        return 0


def save_seq(seq: int) -> None:
    STATE.write_text(json.dumps({"last_seq": seq}))


def act(event: dict) -> None:
    data = event["data"]
    summary = data.get("summary") or {}
    tone = summary.get("tone", {}).get("label", data.get("tone"))
    flag = "  <-- CHECK: management sounded " + tone.replace("_", " ") if tone in ("cautious", "negative") else ""
    print(f"\n[{event['seq']}] {data.get('company')} {data.get('quarter') or ''} (tone: {tone}){flag}")
    for item in summary.get("tldr", []):
        print(f"   - {item['text']}")
    print(f"   JSON: {data.get('links', {}).get('json')}")


async def run(url: str, companies: str | None) -> None:
    last = load_seq()
    backoff = 1
    while True:
        query = f"?since={last}" + (f"&companies={companies}" if companies else "")
        try:
            async with websockets.connect(url + query, ping_interval=20) as ws:
                backoff = 1
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") == "hello":
                        print(f"connected (server last_seq={msg['last_seq']}, resuming after {last})")
                        continue
                    if msg.get("type") != "summary.ready" or msg.get("seq", 0) <= last:
                        continue
                    act(msg)
                    last = msg["seq"]
                    save_seq(last)
        except (OSError, websockets.ConnectionClosed) as exc:
            print(f"disconnected ({exc}); reconnecting in {backoff}s")
            await asyncio.sleep(backoff)
            backoff = min(30, backoff * 2)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://127.0.0.1:8000/ws/summaries")
    ap.add_argument("--companies", default=None)
    args = ap.parse_args()
    try:
        asyncio.run(run(args.url, args.companies))
    except KeyboardInterrupt:
        pass
