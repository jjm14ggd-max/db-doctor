"""Masking: what must not leave the server in a tool result."""

from __future__ import annotations

from db_doctor.pii import MASK, is_secret_column, luhn_ok, mask_obj, mask_text


def test_emails_are_masked() -> None:
    assert mask_text("contact ops@example.com now") == "contact *** now"
    assert mask_text("a.b+tag@sub.example.co.kr") == MASK


def test_korean_mobile_numbers_are_masked() -> None:
    for text in ("010-1234-5678", "01012345678", "+82 10-1234-5678", "011-123-4567"):
        assert mask_text(text) == MASK


def test_resident_registration_numbers_are_masked() -> None:
    assert mask_text("990101-1234567") == MASK
    assert mask_text("9901011234567") == MASK


def test_card_numbers_need_luhn() -> None:
    assert luhn_ok("4111111111111111")
    assert mask_text("4111 1111 1111 1111") == MASK
    assert mask_text("4111-1111-1111-1111") == MASK
    assert mask_text("4111111111111111") == MASK
    # A 16 digit order id that fails the checksum stays readable.
    assert mask_text("1234567890123456") == "1234567890123456"


def test_timestamps_prices_and_plans_are_left_alone() -> None:
    for text in ("2026-12-11 01:36:30 +09:00", "1,234,567.89", "Index Scan using orders_pkey",
                 "SELECT 1", "127.0.0.1:5432"):
        assert mask_text(text) == text


def test_secret_columns_are_masked_even_when_the_value_looks_harmless() -> None:
    assert is_secret_column("password")
    assert is_secret_column("api_key")
    assert is_secret_column("비밀번호")
    assert not is_secret_column("created_at")
    row = mask_obj({"user": "app", "password": "hunter2", "token": "abc", "note": MASK})
    assert row["password"] == MASK
    assert row["token"] == MASK
    assert row["user"] == "app"
    assert row["note"] == MASK


def test_none_and_empty_are_not_turned_into_masks() -> None:
    row = mask_obj({"password": None, "token": ""})
    assert row == {"password": None, "token": ""}


def test_nested_structures_are_masked() -> None:
    payload = {"plan": {"Plans": [{"Filter": "(email = 'a@b.com')"}]}, "rows": [{"phone": "010-1111-2222"}]}
    masked = mask_obj(payload)
    assert "a@b.com" not in str(masked)
    assert "010-1111-2222" not in str(masked)


def test_long_strings_are_capped() -> None:
    masked = mask_obj("x" * 5000)
    assert len(masked) < 5000
    assert "chars masked" in masked
    assert len(mask_text("x" * 5000)) == 5000  # mask_text itself never truncates


def test_bytes_become_a_size() -> None:
    assert mask_obj(b"1234") == "<4 bytes>"
