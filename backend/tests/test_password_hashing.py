"""Password hashing is salted bcrypt only and fails closed: no plaintext or unsalted fallback,
and bad stored values are rejected instead of raising."""
import hashlib

import pytest

from app.core import security


def test_hash_is_salted_bcrypt_and_verifies():
    h1, h2 = security.get_password_hash("correct horse"), security.get_password_hash("correct horse")
    assert h1.startswith("$2b$12$") and h1 != h2  # salted
    assert security.verify_password("correct horse", h1)
    assert not security.verify_password("wrong horse", h1)


def test_hashes_made_by_the_old_passlib_path_still_verify():
    import bcrypt
    old = bcrypt.hashpw(b"legacy pw", bcrypt.gensalt(rounds=4)).decode()
    assert security.verify_password("legacy pw", old)


@pytest.mark.parametrize("stored", [
    "firebase_authenticated",                              # OAuth placeholder
    "plain-text-password",                                 # old plaintext fallback
    hashlib.sha256(b"plain-text-password").hexdigest(),    # old unsalted fallback
    "$2b$12$not-a-real-hash",
    "",
])
def test_non_bcrypt_or_malformed_values_never_match_and_never_raise(stored):
    assert security.verify_password("plain-text-password", stored) is False


def test_plaintext_equal_to_stored_value_is_not_accepted():
    # the old fallback accepted the stored string itself as the password
    assert security.verify_password("firebase_authenticated", "firebase_authenticated") is False


def test_long_and_empty_passwords_are_refused():
    with pytest.raises(ValueError):
        security.get_password_hash("a" * 73)
    with pytest.raises(ValueError):
        security.get_password_hash("")
    h = security.get_password_hash("a" * 72)
    assert security.verify_password("a" * 72, h)
    assert security.verify_password("a" * 73, h) is False  # no silent truncation
    assert security.verify_password("", h) is False


def test_missing_bcrypt_fails_closed(monkeypatch):
    h = security.get_password_hash("pw")
    monkeypatch.setattr(security, "_bcrypt", None)
    assert security.verify_password("pw", h) is False
    with pytest.raises(RuntimeError):
        security.get_password_hash("pw")
