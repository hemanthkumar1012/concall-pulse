"""Command line entry point: `python -m concall <command>`. Run with --help for the list."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path

from . import __version__
from .config import PROJECT_ROOT, Settings
from .logging_setup import setup_logging
from .timeutil import now_utc, today_ist

log = logging.getLogger("concall")


def _settings(args: argparse.Namespace) -> Settings:
    s = Settings.from_env(getattr(args, "env", None))
    if getattr(args, "host", None):
        s.host = args.host
    if getattr(args, "port", None):
        s.port = args.port
    setup_logging(s.log_level, s.log_format)
    return s


def _runtime(args: argparse.Namespace):
    from .runtime import Runtime

    return Runtime(_settings(args))


def cmd_up(args: argparse.Namespace, demo: bool = False) -> int:
    import uvicorn

    from .runtime import Runtime
    from .serve import create_app

    settings = _settings(args)
    if demo:
        settings.demo_mode = True
        settings.sources = []
    if getattr(args, "no_bootstrap", False):
        settings.bootstrap_on_start = False
    runtime = Runtime(settings)
    print(f"\n  Concall Pulse {__version__}")
    print(f"  UI         http://{settings.host}:{settings.port}/")
    print(f"  WebSocket  ws://{settings.host}:{settings.port}/ws   (summaries only: /ws/summaries)")
    print(f"  REST       http://{settings.host}:{settings.port}/api/health\n")
    uvicorn.run(create_app(runtime), host=settings.host, port=settings.port, log_level=settings.log_level.lower(),
                ws_ping_interval=20, ws_ping_timeout=20)
    runtime.close()
    return 0


def drain(runtime) -> dict[str, int]:
    """Process everything queued, right here (CLI mode has no background workers)."""
    results: dict[str, int] = {}
    done: set[int] = set()
    while True:
        due = [r for r in runtime.store.due_jobs(now_utc() + timedelta(days=36500), 100) if r["id"] not in done]
        if not due:
            return results
        # oldest first, so each quarter can be compared with the one before it
        for row in sorted(due, key=lambda r: r.get("filed_at") or ""):
            done.add(row["id"])
            status = runtime.pipeline.process(row["id"])
            results[status] = results.get(status, 0) + 1
            print(f"  {row['source']:<3} {row.get('company_key') or '?':<12} {status:<20} {(row.get('subject') or '')[:70]}")


def cmd_backfill(args: argparse.Namespace) -> int:
    runtime = _runtime(args)
    keys = [k.strip().upper() for k in (args.companies or "").split(",") if k.strip()]
    companies = [runtime.registry.get(k) for k in keys] if keys else runtime.registry.watchlist()
    if any(c is None for c in companies):
        print("unknown company key(s); add them to config/companies.yaml", file=sys.stderr)
        return 2
    end = date.fromisoformat(args.to) if args.to else today_ist()
    start = date.fromisoformat(args.from_) if args.from_ else end - timedelta(days=args.days)
    calls = 1 if args.latest_only else args.latest
    print(f"Backfill {', '.join(c.key for c in companies)} from {start} to {end} "
          f"({'all calls' if not calls else f'latest {calls} call(s)'})")
    print(json.dumps(runtime.watcher.backfill(companies, start, end, calls=calls), indent=2))
    if not args.no_process:
        print("Processing...")
        print(json.dumps(drain(runtime), indent=2))
    runtime.close()
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    runtime = _runtime(args)
    for name, poll in runtime.watcher.polls().items():
        try:
            print(f"{name}: {poll()} new concall filing(s)")
        except Exception as exc:
            print(f"{name}: poll failed: {exc}")
    print(json.dumps(drain(runtime), indent=2))
    runtime.close()
    return 0


def cmd_process(args: argparse.Namespace) -> int:
    from .models import Announcement, Classification, FilingKind

    runtime = _runtime(args)
    key = args.company.upper()
    if args.pdf:
        status = runtime.pipeline.process_local_pdf(Path(args.pdf), key)
    else:
        company = runtime.registry.get(key)
        source = "BSE" if "bseindia" in args.url else "NSE" if "nseindia" in args.url else "WEB"
        ann = Announcement(source=source, source_id="url-" + hashlib.sha1(args.url.encode()).hexdigest()[:16],
                           company_name=company.name if company else key,
                           subject="Manually submitted transcript URL", attachment_url=args.url)
        ann_id, _ = runtime.store.upsert_announcement(ann, key, Classification(FilingKind.TRANSCRIPT, 1.0, ["manual"]),
                                                      status="queued")
        status = runtime.pipeline.process(ann_id)
    print(f"status: {status}")
    for s in runtime.store.summaries_for_company(key)[:1]:
        print(f"summary #{s['id']} {s['uid']} -> {runtime.settings.output_dir / key}")
    runtime.close()
    return 0 if status in ("done", "duplicate") else 1


def cmd_search(args: argparse.Namespace) -> int:
    runtime = _runtime(args)
    companies = [c.strip().upper() for c in (args.companies or "").split(",") if c.strip()] or None
    for h in runtime.search.search(args.query, companies, args.limit):
        print(f"\n[{h['company_key']} {h['period_label'] or ''}] {h['speaker']} ({h['role']}) "
              f"via {'+'.join(h['matched_by'])}")
        print(f"  {h['text'][:400]}")
    runtime.close()
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    from .search import ask

    runtime = _runtime(args)
    companies = [c.strip().upper() for c in (args.companies or "").split(",") if c.strip()] or None
    result = ask(args.question, runtime.search, runtime.llm if runtime.summarizer else None, companies)
    if not result["answer"]:
        print(result.get("note") or "The transcripts do not answer that.")
    for point in result["answer"]:
        print(f"\n- {point['text']}")
        for c in point["citations"]:
            print(f"    [{c['company_key']} {c['period_label'] or ''}, {c['speaker']}] \"{c['quote'][:160]}...\"")
    runtime.close()
    return 0


def cmd_reindex(args: argparse.Namespace) -> int:
    """Rebuild the search index from stored transcripts (after changing embedding settings, say)."""
    from .extract import transcript_from_text

    runtime = _runtime(args)
    total = 0
    for row in runtime.store.latest_summaries(limit=100000):
        full = runtime.store.get_summary(row["id"])
        doc = runtime.store.get_document(full["document_id"])
        if not doc or not doc.get("text_path") or not Path(doc["text_path"]).exists():
            continue
        turns = transcript_from_text(Path(doc["text_path"]).read_text(encoding="utf-8")).turns
        total += runtime.search.index_summary(row["id"], row["company_key"], row["period_label"], row["call_date"], turns)
    print(f"indexed {total} passages; {runtime.search.stats()}")
    runtime.close()
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    settings = _settings(args)
    dest = Path(args.out) if args.out else PROJECT_ROOT / "samples"
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    for summary_json in sorted(settings.output_dir.glob("*/*/summary.json")):
        src = summary_json.parent
        target = dest / f"{src.parent.name}_{src.name}"
        target.mkdir(parents=True, exist_ok=True)
        for name in ("summary.json", "summary.v1.json", "summary.md", "comparison.json", "transcript.txt",
                     "transcript_raw.txt", "turns.json"):
            if (src / name).exists():
                shutil.copyfile(src / name, target / name)
        pdf = src / "source.pdf"
        if pdf.exists() and pdf.stat().st_size <= args.max_pdf_mb * 1024 * 1024:
            shutil.copyfile(pdf, target / "source.pdf")
        count += 1
        print(f"exported {target.name}")
    print(f"{count} sample folder(s) in {dest}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from .extract.pdf import ocr_available
    from .ingest.http import HAVE_CURL_CFFI

    settings = _settings(args)
    failures = 0

    def check(name: str, ok: bool, detail: str = "", optional: bool = False) -> None:
        nonlocal failures
        failures += 0 if ok or optional else 1
        mark = "ok" if ok else ("--" if optional else "!!")
        print(f"  [{mark}] {name}{': ' + detail if detail else ''}")

    print(f"Concall Pulse {__version__} doctor\n")
    check("python", sys.version_info >= (3, 10), sys.version.split()[0])
    for mod in ("starlette", "uvicorn", "pdfplumber", "pypdfium2", "lxml", "pydantic", "requests", "yaml"):
        try:
            __import__(mod)
            check(f"module {mod}", True)
        except ImportError:
            check(f"module {mod}", False, "pip install -r requirements.txt")
    ws = any(_has(m) for m in ("websockets", "wsproto"))
    check("WebSocket support", ws, "" if ws else "pip install 'uvicorn[standard]'")
    check("numpy (fast vector search)", _has("numpy"), optional=True)
    check("curl_cffi (Chrome TLS fingerprint for NSE)", HAVE_CURL_CFFI, "recommended", optional=True)
    check("tesseract OCR", ocr_available(settings.tesseract_cmd), "only needed for scanned PDFs", optional=True)
    check("GEMINI_API_KEY", bool(settings.gemini_api_key))
    if settings.gemini_api_key:
        try:
            from .summarize.llm import GeminiClient

            client = GeminiClient(settings)
            models = client.list_models()
            check("Gemini models", bool(models),
                  f"{len(models)} available; map={client.candidates('map')[:1]} reduce={client.candidates('reduce')[:1]} "
                  f"embed={client.candidates('embed')[:1]}")
        except Exception as exc:
            check("Gemini", False, str(exc))
    if not args.offline:
        from .ingest.bse import BSEClient
        from .ingest.nse import NSEClient

        settings.http_max_retries = 1
        try:
            rows = NSEClient(settings).announcements(today_ist() - timedelta(days=1), today_ist())
            check("NSE announcements API", True, f"{len(rows)} rows for yesterday + today")
        except Exception as exc:
            check("NSE announcements API", False, str(exc)[:160])
        try:
            _, total = BSEClient(settings).announcements_page(1, today_ist(), today_ist())
            check("BSE announcements API", True, f"{total} announcements today")
        except Exception as exc:
            check("BSE announcements API", False, f"{str(exc)[:140]} (BSE refuses most non-Indian IPs)")
    print("\nAll good." if not failures else f"\n{failures} check(s) failed.")
    return 0 if not failures else 1


def _has(module: str) -> bool:
    try:
        __import__(module)
        return True
    except ImportError:
        return False


def cmd_models(args: argparse.Namespace) -> int:
    from .summarize.llm import GeminiClient

    client = GeminiClient(_settings(args))
    for name, methods in sorted(client.list_models().items()):
        print(f"{name:<45} {', '.join(methods)}")
    print(f"\nmap:    {client.candidates('map')}\nreduce: {client.candidates('reduce')}\nembed:  {client.candidates('embed')}")
    return 0


def cmd_requeue(args: argparse.Namespace) -> int:
    from .storage import Store

    store = Store(_settings(args).db_path)
    rows = store.list_announcements(status=args.status, limit=10000)
    for r in rows:
        store.set_status(r["id"], "queued")
    print(f"requeued {len(rows)} filing(s) that were {args.status!r}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # old Windows consoles choke on some subject lines
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(prog="concall", description="Real-time NSE/BSE concall transcript pipeline")
    parser.add_argument("--env", help="path to a .env file")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("up", help="start watcher + pipeline + UI + WebSocket (the one command)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--no-bootstrap", action="store_true", help="skip fetching the latest quarter on first start")

    p = sub.add_parser("demo", help="replay committed samples through the UI and WebSocket (no network)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)

    p = sub.add_parser("backfill", help="fetch past concalls on demand")
    p.add_argument("--companies", help="comma-separated keys (default: whole watch-list)")
    p.add_argument("--days", type=int, default=120)
    p.add_argument("--from", dest="from_")
    p.add_argument("--to")
    p.add_argument("--latest", type=int, default=None, help="only the N most recent calls per company")
    p.add_argument("--latest-only", action="store_true", help="same as --latest 1")
    p.add_argument("--no-process", action="store_true", help="queue only, process later")

    sub.add_parser("watch", help="one polling cycle of every source, then process").add_argument("--once", action="store_true")

    p = sub.add_parser("process", help="process one transcript PDF (local file or URL)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--pdf")
    g.add_argument("--url")
    p.add_argument("--company", required=True)

    p = sub.add_parser("search", help="hybrid keyword + semantic search across all transcripts")
    p.add_argument("query")
    p.add_argument("--companies")
    p.add_argument("--limit", type=int, default=8)

    p = sub.add_parser("ask", help="ask a question across all transcripts, answered with citations")
    p.add_argument("question")
    p.add_argument("--companies")

    sub.add_parser("reindex", help="rebuild the search index")

    p = sub.add_parser("export-samples", help="copy finished outputs into samples/")
    p.add_argument("--out")
    p.add_argument("--max-pdf-mb", type=float, default=3.0)

    sub.add_parser("doctor", help="check the setup").add_argument("--offline", action="store_true")
    sub.add_parser("models", help="list Gemini models your key can use")
    sub.add_parser("requeue", help="put filings back in the queue").add_argument("--status", default="failed")

    args = parser.parse_args(argv)
    handlers = {
        "up": cmd_up, "demo": lambda a: cmd_up(a, demo=True), "backfill": cmd_backfill, "watch": cmd_watch,
        "process": cmd_process, "search": cmd_search, "ask": cmd_ask, "reindex": cmd_reindex,
        "export-samples": cmd_export, "doctor": cmd_doctor, "models": cmd_models, "requeue": cmd_requeue,
    }
    if not args.cmd:
        parser.print_help()
        return 1
    return handlers[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
