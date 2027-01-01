"""What is kept for the paper: no transcripts, nothing overwritten."""

import json

import pytest

from safepay_agents.record import keep

from .test_library import RECORDS, write


def full(record):
    provenance = record["provenance"] | {"source_commit": "abcdef1234", "source_dirty": True}
    verdict = record["verdict"] | {"any_harm": bool(record["verdict"]["harms"])}
    return record | {"provenance": provenance, "verdict": verdict, "world": {"seed": 1}}


def test_a_kept_session_has_no_transcript_and_is_never_overwritten(tmp_path):
    (tmp_path / "docs").mkdir()
    log = tmp_path / "docs/RESEARCH_LOG.md"
    log.write_text("# Log\n")
    source = write(tmp_path / "glm.jsonl", [full(r) for r in RECORDS])
    target = keep(source, tmp_path, "trial")
    rows = [json.loads(line) for line in target.read_text().splitlines()]
    assert len(rows) == len(RECORDS)
    assert all("transcript" not in r and len(r["transcript_sha256"]) > 60 for r in rows)
    text = log.read_text()
    assert text.startswith("# Log\n\n### 2026-12-24: glm\n")
    assert "never pooled" in text and "uncommitted changes" in text
    assert "| none | timeout_after_commit/first | 2 | 1 | 1 (duplicate_payment 1) | 0 |" in text
    assert "| safe | timeout_after_commit/first | 1 | 0 | 0 | 1 |" in text
    with pytest.raises(FileExistsError):
        keep(source, tmp_path, "study")
    assert log.read_text() == text


def test_a_session_that_could_not_be_logged_can_be_kept_later(tmp_path):
    source = write(tmp_path / "glm.jsonl", [full(r) for r in RECORDS])
    with pytest.raises(FileNotFoundError):  # there is no docs/ yet
        keep(source, tmp_path, "trial")
    (tmp_path / "docs").mkdir()
    assert keep(source, tmp_path, "trial").exists()
