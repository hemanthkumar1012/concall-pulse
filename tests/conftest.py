from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

from concall.config import Company, Settings  # noqa: E402

FIX = Path(__file__).parent / "fixtures"

ACME = Company(key="ACMEWID", name="Acme Widgets Limited", nse_symbol="ACMEWID", bse_code="599999",
               isin="INE999Z01011", sector="Industrial Machinery", aliases=("Acme Widgets",))


@pytest.fixture
def fixtures() -> Path:
    return FIX


@pytest.fixture
def transcript_pdf() -> bytes:
    return (FIX / "acme_q2fy27_transcript.pdf").read_bytes()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = Settings()
    s.data_dir = tmp_path / "data"
    companies = tmp_path / "companies.yaml"
    companies.write_text(
        "companies:\n"
        "  - key: ACMEWID\n    name: Acme Widgets Limited\n    nse_symbol: ACMEWID\n    bse_code: '599999'\n"
        "    isin: INE999Z01011\n    sector: Industrial Machinery\n    aliases: [Acme Widgets]\n",
        encoding="utf-8",
    )
    s.companies_file = companies
    s.gemini_api_key = None
    s.bootstrap_on_start = False
    s.poll_interval = 0.05
    s.off_hours_poll_interval = 0.05
    s.ocr_enabled = True
    s.llm_concurrency = 2
    s.chunk_tokens = 600          # force several chunks on the small fixture
    s.chunk_overlap_tokens = 60
    s.ensure_dirs()
    return s
