# Sample outputs

One folder per company and quarter, produced by the pipeline itself:

```bash
python -m concall backfill --latest 2 --days 200      # last two calls: fetch, extract, summarise, compare
python -m concall export-samples                      # copy the outputs here
```

(`make_samples.bat` on Windows does both, plus the set-up.) Run it from an Indian network: BSE's API refuses most non-Indian IPs.

Each folder contains:

| File | What it is |
|---|---|
| `source.pdf` | the transcript PDF as filed on the exchange (when under 3 MB) |
| `transcript_raw.txt` | raw text of every page, before any cleaning |
| `transcript.txt` | cleaned transcript: covering letter, running headers/footers and page numbers removed, paragraphs reflowed |
| `turns.json` | speaker turns with role (moderator / management / analyst), analyst firm and section (opening / Q&A) |
| `summary.json` | full summary, schema 2.0: every item with verbatim evidence, plus tone, participants and quality |
| `summary.v1.json` | the same summary in the exact schema from the assignment brief |
| `summary.md` | human-readable Markdown |
| `comparison.json` | what changed since the company's previous call (on the newer quarter) |

`python -m concall demo` replays these summaries through the UI and the WebSocket feed without any network access.
