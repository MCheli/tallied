"""Password hashing: argon2id only; the retired SHA-256 format no longer logs in (CodeQL #13, #21, #22; #197)."""
import pytest

from app.models.user import User
from app.services.passwords import hash_password, needs_rehash, verify_and_upgrade, verify_password

# 64 lowercase hex characters: the shape of the retired unsalted SHA-256 format. Not a real hash of anything used here.
RETIRED_SHA256_SHAPE = "ab" * 32


def _user(db, email: str, password_hash: str, provider: str = "local") -> User:
    user = User(email=email, password_hash=password_hash, display_name="Claudius Banks", auth_provider=provider,
                is_admin=False, is_active=True, status="active")
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def no_tenant_schema(monkeypatch):
    # A first login auto-creates the user's tenant schema, which needs Postgres; these tests run on SQLite.
    monkeypatch.setattr("app.api.auth.create_tenant_schema", lambda schema_name: None)


def _login(client, email: str, password: str):
    from app.middleware.rate_limit import login_limiter

    login_limiter._requests.clear()
    return client.post("/api/v1/auth/login", json={"email": email, "password": password})


def test_new_hash_is_argon2id_and_round_trips():
    stored = hash_password("demo123")
    assert stored.startswith("$argon2id$")
    assert hash_password("demo123") != stored  # salted
    assert verify_password("demo123", stored)
    assert not verify_password("demo124", stored)
    assert not needs_rehash(stored)


def test_empty_or_unknown_hash_never_verifies():
    assert not verify_password("", "")
    assert not verify_password("anything", "")
    assert not verify_password("demo123", "demo123")  # plaintext is not a format we accept
    assert not verify_password("demo123", "$argon2id$garbage")
    assert not verify_password("demo123", RETIRED_SHA256_SHAPE)  # the retired SHA-256 format


def test_verify_and_upgrade_leaves_hash_alone_on_wrong_password():
    stored = hash_password("demo123")
    user = User(email="x@test.dev", password_hash=stored)
    assert not verify_and_upgrade(user, "wrong")
    assert user.password_hash == stored


def test_verify_and_upgrade_rehashes_outdated_argon2_parameters():
    from argon2 import PasswordHasher

    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash("demo123")
    user = User(email="y@test.dev", password_hash=weak)
    assert needs_rehash(weak)
    assert verify_and_upgrade(user, "demo123")
    assert user.password_hash != weak
    assert not needs_rehash(user.password_hash)


def test_login_with_argon2_hash_and_wrong_password(client, db_session, no_tenant_schema):
    _user(db_session, "argon@test.dev", hash_password("demo123"))
    assert _login(client, "argon@test.dev", "demo123").status_code == 200
    assert _login(client, "argon@test.dev", "demo124").status_code == 401


def test_retired_sha256_hash_cannot_log_in_and_is_untouched(client, db_session):
    user = _user(db_session, "retired@test.dev", RETIRED_SHA256_SHAPE)
    assert _login(client, "retired@test.dev", "demo123").status_code == 401
    db_session.refresh(user)
    assert user.password_hash == RETIRED_SHA256_SHAPE


def test_google_only_user_cannot_password_login_and_is_untouched(client, db_session):
    user = _user(db_session, "google@test.dev", "", provider="google")
    assert _login(client, "google@test.dev", "").status_code == 401
    assert _login(client, "google@test.dev", "anything").status_code == 401
    db_session.refresh(user)
    assert user.password_hash == ""
