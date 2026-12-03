from __future__ import annotations

import json

import httpx
import pytest
from selectolax.lexbor import LexborHTMLParser, SelectolaxError

from src.core.scrapers.dom import parse_html
from src.probe_boards import probe_row
from src.shared.dom_selectors import select_css

BOARD_URL = "https://example.com/"
SYSTEMS = r":matchesOwn(^\s*citema systems\s*$)"


@pytest.mark.asyncio
async def test_ci_dom_probe_requires_exact_direct_employer_cell() -> None:
    source = """
    <table id="jobs-table"><tbody>
        <tr role="link" onclick="window.location.href='/jobs/right'">
            <td>Engineer</td><td>Remote</td><td> citema systems </td>
        </tr>
        <tr role="link" onclick="window.location.href='/jobs/other'">
            <td>Engineer</td><td>Remote</td><td>citema systems services</td>
        </tr>
        <tr role="link" onclick="window.location.href='/jobs/nested'">
            <td>Engineer</td><td>Remote</td><td><span>citema systems</span></td>
        </tr>
    </tbody></table>"""
    row = {
        "board_slug": "example-careers",
        "board_url": BOARD_URL,
        "monitor_type": "dom",
        "monitor_config": json.dumps(
            {"onclick_selector": f'#jobs-table tbody tr[role="link"]:has(td:nth-child(3){SYSTEMS})'}
        ),
    }
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, text=source, headers={"Content-Type": "text/html"})
    )
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_row(row, client)
    assert result.status == "ok"
    assert result.message == "production extractor: 1 jobs"


def test_detail_scope_checks_exact_employer_after_company_heading() -> None:
    config = {
        "scope": rf"body:has(h3:matchesOwn(^\s*Unternehmen\s*$) + p{SYSTEMS})",
        "steps": [{"tag": "h2", "field": "title"}],
    }
    posting = "<h2>Engineer</h2><h3> Unternehmen </h3><p> citema systems </p>"
    assert parse_html(posting, config).title == "Engineer"
    with pytest.raises(ValueError, match="scope did not match"):
        parse_html(posting.replace("citema systems", "citema systems services"), config)
    with pytest.raises(ValueError, match="scope did not match"):
        parse_html(posting.replace("Unternehmen", "Standort"), config)


def test_native_own_text_does_not_use_regex_or_leave_temporary_attributes() -> None:
    tree = LexborHTMLParser("<p>citema systems</p>")
    with pytest.raises(SelectolaxError):
        select_css(tree, r"p:matchesOwn(^citema.*$)")
    (selected,) = select_css(tree, f"p{SYSTEMS}")
    assert selected.html == "<p>citema systems</p>"
