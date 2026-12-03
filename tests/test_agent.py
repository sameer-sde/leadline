import asyncio
import json
from datetime import date

import pymupdf
import pytest

import leadline.mcp_server as mcp_server
from leadline.agent import analyze_quote, parse_duration
from leadline.cli import main as cli_main
from leadline.quote_clock import ProjectTerms
from leadline.workdays import Duration
from tests.test_extract_quote import PAGE_1, PAGE_2, StubLLM, good_response


@pytest.fixture
def quote_pdf(tmp_path):
    pdf = pymupdf.open()
    for text in (PAGE_1, PAGE_2):
        pdf.new_page().insert_text((50, 72), text, fontsize=9)
    path = tmp_path / "abb-quote.pdf"
    pdf.save(path)
    return path


def project(**kw):
    return ProjectTerms(**({"required_on_site": date(2027, 6, 1), "as_of": date(2026, 12, 3),
                            "review": Duration.of(2, "weeks"), "transit": Duration.of(1, "weeks")} | kw))


def test_parse_duration():
    assert parse_duration("12-14 weeks") == Duration.between(12, 14, "weeks")
    assert parse_duration("12 to 14 weeks") == Duration.between(12, 14, "weeks")
    assert parse_duration("10 working days") == Duration.of(10, "working_days")
    assert parse_duration("1 week") == Duration.of(1, "weeks")
    with pytest.raises(ValueError):
        parse_duration("soon")


def test_confident_answer_needs_no_handoff(quote_pdf):
    a = analyze_quote(quote_pdf, project(), StubLLM(good_response()))
    assert a.result.latest_safe_po == date(2026, 12, 22)
    assert a.confidence == 0.95
    assert not a.handoff.required
    assert {e.field for e in a.evidence} >= {"trigger", "lead_time", "drawings_after_po"}
    assert a.run["offline"] is True and a.run["cost_usd"] == 0.0


def test_unknown_trigger_hands_off_with_vendor_question(quote_pdf):
    r = good_response(trigger=None)
    a = analyze_quote(quote_pdf, project(), StubLLM(r))
    assert a.handoff.required
    assert a.confidence <= 0.5
    assert "what starts the quoted lead time of 12-14 weeks" in a.handoff.vendor_question


def test_no_lead_time_means_no_dates_and_a_handoff(quote_pdf):
    r = good_response(lead_time=None)
    a = analyze_quote(quote_pdf, project(), StubLLM(r))
    assert a.result is None and a.confidence == 0.0 and a.handoff.required


def test_cli_json_output(quote_pdf, monkeypatch, capsys):
    monkeypatch.setattr("leadline.cli.from_env", lambda: StubLLM(good_response()))
    code = cli_main(["quote", str(quote_pdf), "--on-site", "2027-06-01", "--review", "2 weeks",
                     "--as-of", "2026-12-03", "--json"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["result"]["latest_safe_po"] == "2026-12-22"
    assert out["handoff"]["required"] is False


def test_mcp_tool_is_listed_and_callable(quote_pdf, monkeypatch):
    monkeypatch.setattr(mcp_server, "from_env", lambda: StubLLM(good_response()))

    async def go():
        tools = await mcp_server.server.list_tools()
        assert "quote_clock" in {t.name for t in tools}
        return await mcp_server.server.call_tool("quote_clock", {
            "quote_pdf": str(quote_pdf), "required_on_site": "2027-06-01",
            "review_period": "2 weeks", "as_of": "2026-12-03"})

    result = asyncio.run(go())
    text = json.dumps(result, default=str)
    assert "2026-12-22" in text
