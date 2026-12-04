"""
Password hashing — argon2id only.

Hashes are argon2id (`$argon2id$...`, salted, memory-hard; argon2-cffi's RFC 9106
low-memory profile: 64 MiB, t=3, p=4). The bare unsalted SHA-256 format that came before
was retired on 2026-12-04 (#197) once no stored hash in the app or demo database used it;
such a hash now refuses to log in like any other unknown format. Google-only users have an
empty hash and never verify.

API keys are not passwords: they are high-entropy random tokens hashed with a peppered
HMAC-SHA-256 in app/models/api_key.py, which is the right tool for them.
"""
import logging

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.models.user import User

logger = logging.getLogger("tallied")

ARGON2ID_PREFIX = "$argon2id$"
_ph = PasswordHasher()  # argon2id, RFC 9106 low-memory profile


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(password: str, stored: str) -> bool:
    """True when `password` matches the argon2id hash `stored`."""
    if not stored:
        return False  # Google-only users have no password
    if not stored.startswith(ARGON2ID_PREFIX):
        logger.warning("Password hash in an unknown format; refusing login")
        return False
    try:
        return _ph.verify(stored, password)
    except VerifyMismatchError:
        return False
    except (InvalidHashError, VerificationError) as e:
        logger.warning("Unreadable argon2 password hash: %s", e)
        return False


def needs_rehash(stored: str) -> bool:
    if not stored.startswith(ARGON2ID_PREFIX):
        return True
    return _ph.check_needs_rehash(stored)


def verify_and_upgrade(user: User, password: str) -> bool:
    """Verify the user's password; on success, rewrite a hash made with outdated argon2 parameters.

    Changes `user.password_hash` in the session; the caller commits.
    """
    stored = user.password_hash or ""
    if not verify_password(password, stored):
        return False
    if needs_rehash(stored):
        user.password_hash = hash_password(password)
        logger.info("Rehashed password with current argon2id parameters for user %s", user.id)
    return True
