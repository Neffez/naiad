import asyncio
import copy
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import bcrypt
import pytest
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine

from naiad.api.auth import LoginThrottle, _auto_login_enabled, _check_password, _match_by_prefix
from naiad.api.schemas import LoginRequest
from naiad.config import AppConfig
from naiad.dependencies import _LAST_USED_THROTTLE, require_auth, touch_token_last_used
from naiad.domain.models import AuthToken, UserPreference
from tests.conftest import MINIMAL_CONFIG_DATA


def _token(value: str) -> AuthToken:
    return AuthToken(
        token=value,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )


def test_touch_token_last_used_throttles_writes() -> None:
    """last_used_at is recorded on first use, left alone within the throttle
    window, and refreshed once the window has elapsed (avoids a write per request)."""
    with _mem_session() as session:
        tok = _token("tttttttt0000")
        session.add(tok)
        session.commit()

        t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        touch_token_last_used(session, tok, t0)  # was None → records
        first = session.get(AuthToken, "tttttttt0000").last_used_at
        assert first is not None and first.replace(tzinfo=UTC) == t0

        # Within the window → unchanged.
        touch_token_last_used(session, tok, t0 + timedelta(seconds=5))
        again = session.get(AuthToken, "tttttttt0000").last_used_at
        assert again is not None and again.replace(tzinfo=UTC) == t0

        # Past the window → refreshed.
        later = t0 + _LAST_USED_THROTTLE + timedelta(seconds=1)
        touch_token_last_used(session, tok, later)
        updated = session.get(AuthToken, "tttttttt0000").last_used_at
        assert updated is not None and updated.replace(tzinfo=UTC) == later


def test_match_by_prefix_unique() -> None:
    tokens = [_token("aaaaaaaa1111"), _token("bbbbbbbb2222")]
    match = _match_by_prefix(tokens, "aaaaaaaa")
    assert match.token == "aaaaaaaa1111"


def test_match_by_prefix_not_found() -> None:
    tokens = [_token("aaaaaaaa1111")]
    with pytest.raises(HTTPException) as exc:
        _match_by_prefix(tokens, "zzzzzzzz")
    assert exc.value.status_code == 404


def test_match_by_prefix_ambiguous_rejected() -> None:
    """Two tokens sharing an 8-char prefix must not silently revoke one."""
    tokens = [_token("aaaaaaaa1111"), _token("aaaaaaaa2222")]
    with pytest.raises(HTTPException) as exc:
        _match_by_prefix(tokens, "aaaaaaaa")
    assert exc.value.status_code == 409


def test_match_by_prefix_requires_full_prefix() -> None:
    """A partial prefix is no longer accepted (exact 8-char equality)."""
    tokens = [_token("aaaaaaaa1111")]
    with pytest.raises(HTTPException) as exc:
        _match_by_prefix(tokens, "aaaa")
    assert exc.value.status_code == 404


def _mem_session() -> Session:
    eng = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(eng)
    return Session(eng)


def test_auto_login_enabled_db_pref_overrides_yaml(minimal_config: AppConfig) -> None:
    """The Settings toggle (DB pref) must take effect over the YAML default."""
    # YAML default is disabled.
    assert minimal_config.auth.auto_login.enabled is False

    with _mem_session() as session:
        # No pref → falls back to YAML (disabled).
        assert _auto_login_enabled(minimal_config, session) is False

        # Pref enables it.
        session.add(UserPreference(key="auto_login_enabled", value="1"))
        session.commit()
        assert _auto_login_enabled(minimal_config, session) is True

        # Pref disables it.
        pref = session.get(UserPreference, "auto_login_enabled")
        assert pref is not None
        pref.value = "0"
        session.add(pref)
        session.commit()
        assert _auto_login_enabled(minimal_config, session) is False


def test_check_password_bcrypt_and_plain() -> None:
    hashed = bcrypt.hashpw(b"secret", bcrypt.gensalt()).decode()
    assert _check_password("secret", hashed) is True
    assert _check_password("wrong", hashed) is False
    assert _check_password("plain", "plain") is True
    assert _check_password("plain", "") is False


# ── require_auth ingress trust (Phase 6d) ─────────────────────────────────────


def _password_config() -> AppConfig:
    data = copy.deepcopy(MINIMAL_CONFIG_DATA)
    data["auth"] = {"mode": "password", "password": ""}  # locked-out without ingress
    return AppConfig.model_validate(data)


def _fake_request(client_ip: str, headers: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(client=SimpleNamespace(host=client_ip), headers=headers)


def test_require_auth_passes_for_ingress_request() -> None:
    """A Supervisor-proxied request is accepted in password mode without a token."""
    config = _password_config()
    request = _fake_request("172.30.32.2", {"X-Ingress-Path": "/api/hassio_ingress/tok"})
    with _mem_session() as session:
        # Should not raise despite mode=password and no credentials.
        assert asyncio.run(require_auth(request, config, session, None)) is None


def test_require_auth_rejects_direct_request_without_token() -> None:
    """The direct port (no ingress headers, real client IP) still needs a token."""
    config = _password_config()
    request = _fake_request("192.168.1.50", {})
    with _mem_session() as session, pytest.raises(HTTPException) as exc:
        asyncio.run(require_auth(request, config, session, None))
    assert exc.value.status_code == 401


# ── Login throttling (M-1) ────────────────────────────────────────────────────


def test_login_throttle_locks_after_free_attempts() -> None:
    t = {"now": 1000.0}
    th = LoginThrottle(free_attempts=3, base_lockout_s=60.0, clock=lambda: t["now"])
    ip = "1.2.3.4"
    for _ in range(3):
        assert th.retry_after(ip) == 0.0  # within the free allowance
        th.record_failure(ip)
    th.record_failure(ip)  # exceeds the allowance → locked
    assert th.retry_after(ip) == pytest.approx(60.0)
    t["now"] += 61
    assert th.retry_after(ip) == 0.0  # lockout elapsed


def test_login_throttle_backoff_grows_and_caps() -> None:
    t = {"now": 0.0}
    th = LoginThrottle(
        free_attempts=0, base_lockout_s=10.0, max_lockout_s=40.0, clock=lambda: t["now"]
    )
    th.record_failure("ip")
    assert th.retry_after("ip") == pytest.approx(10.0)
    t["now"] += 11
    th.record_failure("ip")
    assert th.retry_after("ip") == pytest.approx(20.0)
    t["now"] += 21
    th.record_failure("ip")
    assert th.retry_after("ip") == pytest.approx(40.0)
    t["now"] += 41
    th.record_failure("ip")
    assert th.retry_after("ip") == pytest.approx(40.0)  # capped at max_lockout_s


def test_login_throttle_success_clears_and_is_per_ip() -> None:
    th = LoginThrottle(free_attempts=1)
    th.record_failure("a")
    th.record_failure("a")
    assert th.retry_after("a") > 0
    assert th.retry_after("b") == 0.0  # other IPs are unaffected
    th.record_success("a")
    assert th.retry_after("a") == 0.0  # a correct login clears the counter


def _password_login_config() -> AppConfig:
    hashed = bcrypt.hashpw(b"correct horse", bcrypt.gensalt()).decode()
    data = copy.deepcopy(MINIMAL_CONFIG_DATA)
    data["auth"] = {"mode": "password", "password": hashed}
    return AppConfig.model_validate(data)


def test_login_endpoint_locks_out_after_repeated_failures(monkeypatch) -> None:
    """Wrong passwords from one IP eventually yield 429, even with the right pw."""
    from naiad.api import auth as auth_mod

    monkeypatch.setattr(
        auth_mod, "_login_throttle", LoginThrottle(free_attempts=2, base_lockout_s=30.0)
    )
    config = _password_login_config()
    request = _fake_request("9.9.9.9", {})

    with _mem_session() as session:
        for _ in range(3):  # 3 wrong guesses (free_attempts=2) → locked
            with pytest.raises(HTTPException) as exc:
                asyncio.run(auth_mod.login(LoginRequest(password="nope"), request, config, session))
            assert exc.value.status_code == 401

        # Now locked: even the correct password is refused with 429 + Retry-After.
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                auth_mod.login(LoginRequest(password="correct horse"), request, config, session)
            )
        assert exc.value.status_code == 429
        assert "Retry-After" in (exc.value.headers or {})


def test_login_endpoint_success_issues_token_and_clears(monkeypatch) -> None:
    from naiad.api import auth as auth_mod

    throttle = LoginThrottle(free_attempts=5)
    monkeypatch.setattr(auth_mod, "_login_throttle", throttle)
    config = _password_login_config()
    request = _fake_request("9.9.9.9", {})

    with _mem_session() as session:
        # One wrong attempt, then the correct password succeeds and clears state.
        with pytest.raises(HTTPException):
            asyncio.run(auth_mod.login(LoginRequest(password="nope"), request, config, session))
        resp = asyncio.run(
            auth_mod.login(LoginRequest(password="correct horse"), request, config, session)
        )
        assert resp.token
        assert throttle.retry_after("9.9.9.9") == 0.0


def test_issuing_a_token_prunes_expired_ones() -> None:
    from datetime import UTC, datetime, timedelta

    from sqlmodel import Session, SQLModel, create_engine, select

    from naiad.api.auth import _issue_token
    from naiad.domain.models import AuthToken

    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(AuthToken(token="old", expires_at=datetime.now(UTC) - timedelta(days=1)))
        session.commit()
        _issue_token("phone", session)
        tokens = [t.token for t in session.exec(select(AuthToken)).all()]
    assert "old" not in tokens
    assert len(tokens) == 1


def test_check_password_accepts_2y_bcrypt_prefix() -> None:
    import bcrypt

    from naiad.api.auth import _check_password

    hashed = bcrypt.hashpw(b"secret", bcrypt.gensalt(rounds=4)).decode()
    assert _check_password("secret", "$2y$" + hashed[4:])


async def test_parallel_logins_cannot_bypass_the_throttle(monkeypatch) -> None:
    """Attempts are counted before the password check is awaited, so a burst of
    concurrent requests is limited like a sequential one."""
    from naiad.api import auth as auth_api

    checks = 0

    def slow_check(provided: str, stored: str) -> bool:
        nonlocal checks
        checks += 1
        time.sleep(0.02)
        return False

    monkeypatch.setattr(auth_api, "_login_throttle", auth_api.LoginThrottle())
    monkeypatch.setattr(auth_api, "_check_password", slow_check)
    config = SimpleNamespace(auth=SimpleNamespace(mode="password", password="x"))
    request = SimpleNamespace(client=SimpleNamespace(host="10.0.0.9"))

    async def attempt() -> int:
        try:
            await auth_api.login(LoginRequest(password="no"), request, config, None)  # type: ignore[arg-type]
        except HTTPException as e:
            return e.status_code
        return 200

    codes = await asyncio.gather(*(attempt() for _ in range(30)))
    assert checks == 6  # five free attempts plus the one that triggers the lockout
    assert codes.count(429) == 24


def test_login_throttle_survives_a_huge_failure_count() -> None:
    throttle = LoginThrottle(clock=lambda: 0.0)
    for _ in range(3000):
        throttle.record_failure("ip")
    assert throttle.retry_after("ip") == 900.0
