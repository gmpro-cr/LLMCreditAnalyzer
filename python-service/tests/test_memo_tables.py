"""Memo tables: whole words in headings, sensible alignment, no text cut mid-word."""
import io

import pdfplumber
from fastapi.testclient import TestClient

import cam_v2
import main

TRIGGER = ("In the event of a rating downgrade of the Debenture to A+ or below or suspension/withdrawal of the "
           "rating of the Debentures, the coupon steps up by 25 bps for each notch")


def _ctx():
    ins = [{"type": f"{r}% Rated Unsecured Non-Convertible Debentures", "secured": False, "amount_cr": a,
            "pricing": f"{r}% p.a.", "repayment": "- March 2027", "covenant_or_trigger": t}
           for r, a, t in ((7.80, None, TRIGGER), (5.97, 125, None), (5.80, None, None), (6.10, 1052, None))]
    return {"ar": {"topics": {"borrowings": {"instruments": ins}}}}


def _words(markdown):
    res = TestClient(main.app).post("/export-pdf", json={"memo_content": markdown, "company_name": "Test Ltd", "sections": {}})
    assert res.status_code == 200
    with pdfplumber.open(io.BytesIO(res.content)) as pdf:
        return [w for p in pdf.pages for w in p.extract_words()]


def test_trigger_text_is_not_cut_mid_word():
    assert TRIGGER in cam_v2.instruments_table(_ctx())


def test_clip_ends_on_a_word_and_shows_it_was_shortened():
    assert cam_v2.clip("alpha beta gamma", 12) == "alpha beta…"
    assert cam_v2.clip("alpha  beta\ngamma", 40) == "alpha beta gamma"
    assert cam_v2.clip(None, 10) == "—"


def test_only_number_columns_are_right_aligned():
    sep = cam_v2.instruments_table(_ctx()).split("\n")[1]
    assert sep == "|---|---|---:|---|---|---|"
    grid = cam_v2.table(["₹ Cr", "FY25", "FY26"], [["Revenue", "1,200", "(35.2)"], ["DSCR", "—", "1.42x"]])
    assert grid.split("\n")[1] == "|---|---:|---:|"


def test_cell_text_cannot_break_the_table():
    row = cam_v2.table(["A", "B"], [["x | y", "one\ntwo"]]).split("\n")[2]
    assert row == "| x / y | one two |"


def test_pdf_heading_words_stay_whole_and_text_is_left_aligned():
    ins = _ctx()["ar"]["topics"]["borrowings"]["instruments"]
    rows = [[i["type"], "Unsecured", "18.8", "7.00% p.a. to 8.15% p.a. and SOFR + 55 bps to SOFR + 110 bps",
             "From June 2026 (yearly instalment over 2 years)", i["covenant_or_trigger"] or "—"] for i in ins]
    head = ["Instrument", "Nature", "Amount (₹ Cr)", "Pricing", "Repayment", "Security / trigger"]
    words = _words("## Leverage\n\n" + cam_v2.table(head, rows, align_right_from=2))
    texts = [w["text"] for w in words]
    for w in (*" ".join(head).replace("₹", "Rs").split(), "Non-Convertible", "suspension/withdrawal"):
        assert w in texts, w
    # Left-aligned: no line of the trigger starts further left than its first line.
    start = next(w for w in words if w["text"] == "In")
    lines = [w["x0"] for w in words if w["text"] in ("downgrade", "suspension/withdrawal", "Debentures,", "coupon")]
    assert lines and min(lines) >= start["x0"] - 1


def test_pdf_wide_table_keeps_words_whole():
    head = ["Particulars"] + [f"Outstanding{i}" for i in range(7)]
    texts = [w["text"] for w in _words("## T\n\n" + cam_v2.table(head, [["Receivables"] + ["12,345.67"] * 7] * 2))]
    assert "Outstanding6" in texts and texts.count("12,345.67") == 14
