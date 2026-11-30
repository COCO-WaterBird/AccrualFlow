"""
The reply text in the Email_Audit_Log sheet.

The text is what the department wrote, read from the archived EML, with the
quoted original request removed.  No database is needed.
"""

from __future__ import annotations

from email.message import EmailMessage

from backend.app.services.email_archive_service import (
    MAX_REPLY_TEXT_LENGTH,
    extract_reply_text,
)


def _raw(plain: str | None = None, html: str | None = None) -> bytes:
    message = EmailMessage()
    message["Subject"] = "Re: CapEx Completion Update"
    message["From"] = "alex.chen@example.com"
    message["To"] = "finance@example.com"

    if plain is not None:
        message.set_content(plain)
        if html is not None:
            message.add_alternative(html, subtype="html")
    else:
        message.set_content(html, subtype="html")

    message.add_attachment(
        b"workbook",
        maintype="application",
        subtype="octet-stream",
        filename="report.xlsx",
    )
    return message.as_bytes()


def test_gmail_quote_is_removed():
    raw = _raw(
        "Hi Finance,\n\nPO 45700005 is delayed by the supplier.\n\nAlex\n\n"
        "On Tue, Nov 10, 2026 at 9:49 AM accrualflow <finance@example.com> wrote:\n"
        "> Please review the attached PO Completion Report.\n"
    )

    assert extract_reply_text(raw) == (
        "Hi Finance,\n\nPO 45700005 is delayed by the supplier.\n\nAlex"
    )


def test_wrapped_gmail_quote_header_is_removed():
    raw = _raw(
        "Updated, see attached.\n\n"
        "On Tue, Nov 10, 2026 at 9:49 AM accrualflow\n"
        "<finance@example.com> wrote:\n"
        "> Please review.\n"
    )

    assert extract_reply_text(raw) == "Updated, see attached."


def test_outlook_quote_is_removed():
    raw = _raw(
        "Two lines decreased because the scope was cut.\n\n"
        "From: accrualflow <finance@example.com>\n"
        "Sent: Tuesday, November 10, 2026 9:49 AM\n"
        "To: Alex Chen <alex.chen@example.com>\n"
        "Subject: CapEx Completion Update\n\n"
        "Please review the attached report.\n"
    )

    assert extract_reply_text(raw) == (
        "Two lines decreased because the scope was cut."
    )


def test_from_line_in_the_reply_itself_is_kept():
    raw = _raw("From: the plant manager, the figures are final.\n")

    assert extract_reply_text(raw) == (
        "From: the plant manager, the figures are final."
    )


def test_chinese_client_quote_is_removed():
    raw = _raw(
        "已更新，请查收附件。\n\n"
        "在 2026年11月10日 09:49，accrualflow <finance@example.com> 写道：\n"
        "> Please review.\n"
    )

    assert extract_reply_text(raw) == "已更新，请查收附件。"


def test_reply_with_only_the_quote_is_empty():
    raw = _raw("\n\n> On Nov 10, 2026, accrualflow wrote:\n> Please review.\n")

    assert extract_reply_text(raw) == ""


def test_html_only_reply_is_reduced_to_text():
    raw = _raw(
        html=(
            "<html><head><style>p {color: red}</style></head><body>"
            "<p>Completed &amp; checked.</p><div>Alex</div>"
            "<blockquote><p>&gt; Please review.</p></blockquote>"
            "</body></html>"
        )
    )

    assert extract_reply_text(raw) == "Completed & checked.\nAlex"


def test_plain_text_part_is_preferred_over_html():
    raw = _raw("Plain version.", html="<p>HTML version.</p>")

    assert extract_reply_text(raw) == "Plain version."


def test_control_characters_are_removed():
    raw = _raw("Done\x07 and\x0b checked.")

    assert extract_reply_text(raw) == "Done and checked."


def test_very_long_reply_is_truncated_to_fit_a_cell():
    raw = _raw("x" * (MAX_REPLY_TEXT_LENGTH + 500))

    text = extract_reply_text(raw)

    assert text.endswith("…[truncated]")
    assert len(text) < 32767


def test_empty_raw_message_gives_empty_text():
    assert extract_reply_text(b"") == ""
    assert extract_reply_text(None) == ""


# ---------------------------------------------------------------------------
# The Master Excel reads the EML from the path the DAG recorded.
# ---------------------------------------------------------------------------
def test_container_eml_path_is_read_on_the_host(tmp_path, monkeypatch):
    from backend.app.core import config
    from backend.app.services import master_excel_service

    eml = tmp_path / "email_archive" / "2026-11" / "msg" / "reply.eml"
    eml.parent.mkdir(parents=True)
    eml.write_bytes(_raw("Delayed by the supplier.\n\n> quoted\n"))

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    recorded = config.CONTAINER_DATA_DIR / "email_archive/2026-11/msg/reply.eml"

    assert master_excel_service._reply_text(str(recorded)) == (
        "Delayed by the supplier."
    )


def test_missing_eml_is_flagged_not_blank(tmp_path):
    from backend.app.services import master_excel_service

    assert master_excel_service._reply_text(str(tmp_path / "gone.eml")) == (
        master_excel_service.EML_NOT_FOUND_TEXT
    )


def test_message_without_an_archive_has_no_reply_text():
    from backend.app.services import master_excel_service

    assert master_excel_service._reply_text(None) is None
