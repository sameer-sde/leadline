from pathlib import Path

import pymupdf
import pytest

from leadline.citations import CitationStatus, check_citation, normalize
from leadline.pdf_reader import UnreadableDocumentError, load_document

PAGE_1 = (
    "QUOTATION 103989 Rev 2\n"
    "Approval Drawings: 4 to 6 weeks after receipt of purchase order.\n"
    "Switchgear Ready for Shipment: 12 to 14 weeks after return of approved\n"
    "drawings and release to manufacture.\n"
)
PAGE_2 = (
    "Quoted lead-time is approximate time after drawing approval, not after\n"
    "receipt of order. Lead time is subject to change based on factory load-\n"
    "ing. Warranty: 12 months after installation or 18 months after ship-\n"
    "ment, whichever first occurs.\n"
)


def make_pdf(path: Path, pages: list[str]) -> Path:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((72, 72), text, fontsize=10)
    doc.save(path)
    doc.close()
    return path


@pytest.fixture
def quote_doc(tmp_path):
    return load_document(make_pdf(tmp_path / "vero-quote.pdf", [PAGE_1, PAGE_2]))


def test_loads_pages_in_order_with_fingerprint(quote_doc):
    assert quote_doc.doc_id == "vero-quote"
    assert quote_doc.page_count == 2
    assert "QUOTATION 103989" in quote_doc.page(1).text
    assert len(quote_doc.sha256) == 64


def test_exact_quote_is_verified_with_span(quote_doc):
    check = check_citation(quote_doc, 1, "4 to 6 weeks after receipt of purchase order")
    assert check.status is CitationStatus.VERIFIED
    assert check.ok
    assert check.matched_text == "4 to 6 weeks after receipt of purchase order"
    assert quote_doc.page(1).text[check.start:check.end] == check.matched_text


def test_quote_spanning_a_line_break_is_verified(quote_doc):
    check = check_citation(
        quote_doc, 1, "12 to 14 weeks after return of approved drawings and release to manufacture"
    )
    assert check.ok
    assert "\n" in check.matched_text  # the original span still shows the line break


def test_word_hyphenated_across_lines_is_rejoined(quote_doc):
    check = check_citation(quote_doc, 2, "subject to change based on factory loading")
    assert check.ok
    check = check_citation(quote_doc, 2, "18 months after shipment, whichever first occurs")
    assert check.ok


def test_curly_quotes_dashes_and_case_are_forgiven(quote_doc):
    check = check_citation(quote_doc, 2, "QUOTED LEAD–TIME is approximate time after drawing approval")
    assert check.ok


def test_changed_number_is_not_forgiven(quote_doc):
    # The model "remembered" 16 weeks; the document says 14. Must be rejected.
    check = check_citation(quote_doc, 1, "12 to 16 weeks after return of approved drawings")
    assert check.status is CitationStatus.NOT_FOUND
    assert not check.ok


def test_quote_on_another_page_is_flagged(quote_doc):
    check = check_citation(quote_doc, 1, "not after receipt of order")
    assert check.status is CitationStatus.WRONG_PAGE
    assert check.found_on_pages == [2]


def test_fabricated_clause_is_rejected(quote_doc):
    check = check_citation(quote_doc, 2, "Lead time starts at purchase order acceptance")
    assert check.status is CitationStatus.NOT_FOUND


def test_too_short_quote_is_rejected(quote_doc):
    assert check_citation(quote_doc, 1, "weeks").status is CitationStatus.TOO_SHORT


def test_page_that_does_not_exist(quote_doc):
    check = check_citation(quote_doc, 9, "4 to 6 weeks after receipt of purchase order")
    assert check.status is CitationStatus.INVALID_PAGE
    assert check.found_on_pages == [1]


def test_repeated_clause_reports_match_count(tmp_path):
    doc = load_document(make_pdf(tmp_path / "r.pdf", ["Lead time 40 weeks ARO.\nLead time 40 weeks ARO.\n"]))
    assert check_citation(doc, 1, "Lead time 40 weeks ARO").match_count_on_page == 2


def test_pdf_without_text_is_refused(tmp_path):
    doc = pymupdf.open()
    doc.new_page()
    path = tmp_path / "scan.pdf"
    doc.save(path)
    with pytest.raises(UnreadableDocumentError):
        load_document(path)


def test_plain_text_pages_split_on_form_feed(tmp_path):
    path = tmp_path / "email.txt"
    path.write_text("We expect to ship by March 8.\fTwo units completed production.")
    doc = load_document(path)
    assert doc.page_count == 2
    assert check_citation(doc, 2, "Two units completed production").ok


def test_normalize_handles_ligatures_and_spaces():
    assert normalize("conﬁrmed  delivery") == "confirmed delivery"


def test_html_terms_page_is_read_and_citable(tmp_path):
    path = tmp_path / "terms.html"
    path.write_text("<html><head><style>p{}</style><script>var x=1;</script></head><body>"
                    "<nav>Menu Home Products</nav><h1>Terms</h1>"
                    "<p>Warranty: the warranty period ends twelve (12) months after installation or "
                    "eighteen (18) months after shipment, whichever first occurs.</p>"
                    "<p>Prices are valid for 30 days &amp; exclude taxes.</p></body></html>")
    doc = load_document(path)
    text = doc.page(1).text
    assert "var x" not in text and "Menu Home" not in text and "& exclude" in text
    assert check_citation(doc, 1, "eighteen (18) months after shipment, whichever first occurs").ok


def test_long_html_is_split_into_pages():
    from leadline.pdf_reader import html_to_pages
    pages = html_to_pages("".join(f"<p>Clause {i}: " + "x" * 400 + "</p>" for i in range(20)), page_chars=1000)
    assert len(pages) > 5 and all(len(p) <= 1300 for p in pages)


def test_calibri_ligature_glyphs_match_plain_text():
    from leadline.citations import normalize
    assert normalize("Quoted lead-Ɵmes are based on current factory loading") == \
        normalize("Quoted lead-times are based on current factory loading")
    assert normalize("aŌer the eﬀecƟve date, wriƩen, submiƫng") == "after the effective date, written, submitting"
