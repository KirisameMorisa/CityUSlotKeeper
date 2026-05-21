"""Tests for csk.task.remind body formatting (no IO mocking).

Covers P0-E logic: from a list of holdings, derive sorted unique today_hours
and format the email body with resource names + account labels.
"""

from datetime import date

from csk.task.remind import _format_remind_body


def test_format_body_single_account_119():
    today_holdings = [
        {"target_date": "2026-05-04", "hour": 14, "occurrence_id": "o14",
         "resource_id": "95f60c1e-f037-438f-afb0-5ed187145908",  # = RESOURCE_119
         "account": "A"},
        {"target_date": "2026-05-04", "hour": 15, "occurrence_id": "o15",
         "resource_id": "95f60c1e-f037-438f-afb0-5ed187145908",
         "account": "A"},
    ]
    body = _format_remind_body(date(2026, 5, 4), [14, 15], today_holdings)
    assert "2026-05-04" in body
    assert "2 hour(s) booked" in body
    assert "14:00 - 15:00" in body
    assert "15:00 - 16:00" in body
    assert "Study Carrel - 119" in body
    assert "(account A)" in body


def test_format_body_mixed_accounts_and_resources():
    today_holdings = [
        {"target_date": "2026-05-04", "hour": 14, "occurrence_id": "oa14",
         "resource_id": "95f60c1e-f037-438f-afb0-5ed187145908",  # 119
         "account": "A"},
        {"target_date": "2026-05-04", "hour": 16, "occurrence_id": "ob16",
         "resource_id": "03b16231-f374-4981-8cd2-9ea07103a02e",  # 113
         "account": "B"},
    ]
    body = _format_remind_body(date(2026, 5, 4), [14, 16], today_holdings)
    assert "Study Carrel - 119" in body
    assert "Study Carrel - 113" in body
    assert "(account A)" in body
    assert "(account B)" in body


def test_format_body_unknown_resource_falls_back():
    today_holdings = [
        {"target_date": "2026-05-04", "hour": 14, "occurrence_id": "ou14",
         "resource_id": "deadbeef-cafe-1234-5678-000000000000",  # not in RESOURCE_NAME_BY_ID
         "account": "A"},
    ]
    body = _format_remind_body(date(2026, 5, 4), [14], today_holdings)
    # Should not crash; uses first 8 chars of unknown rid
    assert "deadbeef" in body
    assert "(account A)" in body
