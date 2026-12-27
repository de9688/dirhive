# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Two-step sign-in, recovery codes, the policy that requires it, and signed-in browsers."""

import dataclasses
from collections import Counter
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from dirhive import totp
from dirhive.api import create_app
from dirhive.models import AuditEvent, AuthSession, User
from dirhive.types import utcnow

from conftest import PASSWORD, add_user


@pytest.fixture
def make_app(db, settings):
    apps = []

    def make(**changes):
        app = create_app(dataclasses.replace(settings, **changes), db)
        apps.append(app)
        return app

    return make


@pytest.fixture
def app(make_app):
    # The default limit for failed sign-ins (the test settings have 3), so that the stricter
    # limit for wrong codes is the one reached.
    return make_app(login_max_failures=10)


def sign_in(app, username, password=PASSWORD, code=None, user_agent="test-browser"):
    c = TestClient(app, headers={"User-Agent": user_agent})
    body = {"username": username, "password": password}
    if code is not None:
        body["code"] = code
    r = c.post("/api/auth/login", json=body)
    if r.status_code == 200:
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return c, r


def turn_on(c) -> tuple[str, list[str]]:
    setup = c.post("/api/auth/2fa/setup")
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    assert setup.json()["uri"].startswith("otpauth://totp/DirHive%3A")
    assert setup.json()["qr"] and set("".join(setup.json()["qr"])) <= {"0", "1"}
    code = totp.code_at(secret, totp.step_now())
    r = c.post("/api/auth/2fa/enable", json={"secret": secret, "code": code, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return secret, r.json()["recovery_codes"]


def next_code(secret, offset=1):
    return totp.code_at(secret, totp.step_now() + offset)


def test_codes_match_the_rfc_6238_test_vector():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # "12345678901234567890"
    assert totp.code_at(secret, 59 // 30) == "287082"
    assert totp.code_at(secret, 1111111109 // 30) == "081804"
    assert totp.matching_step(secret, "287082", after=None, now=59) == 1
    assert totp.matching_step(secret, "287082", after=1, now=59) is None  # used already
    assert totp.matching_step(secret, "287082", after=None, now=59 + 120) is None  # too late


def test_turning_it_on_needs_the_password_and_a_right_code(db, app):
    add_user(db, "ann")
    c, _ = sign_in(app, "ann")
    other, _ = sign_in(app, "ann", user_agent="another-browser")
    secret = c.post("/api/auth/2fa/setup").json()["secret"]
    code = totp.code_at(secret, totp.step_now())
    assert c.post("/api/auth/2fa/enable", json={"secret": secret, "code": "000000" if code != "000000" else "111111",
                                                "password": PASSWORD}).json()["error"]["code"] == "invalid_code"
    assert c.post("/api/auth/2fa/enable", json={"secret": secret, "code": code, "password": "wrong password"}
                  ).json()["error"]["code"] == "invalid_credentials"
    r = c.post("/api/auth/2fa/enable", json={"secret": secret, "code": code, "password": PASSWORD})
    assert r.status_code == 200
    codes = r.json()["recovery_codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    assert r.json()["enabled"] and r.json()["recovery_codes_left"] == 10
    # Other browsers signed in with the password alone: they are signed out.
    assert other.get("/api/auth/me").status_code == 401
    assert c.get("/api/auth/me").json()["two_factor"]["enabled"] is True
    assert c.post("/api/auth/2fa/setup").json()["error"]["code"] == "already_enabled"
    with db.sessions() as s:
        user = s.scalar(select(User).where(User.username == "ann"))
        assert user.totp_secret == secret and codes[0] not in str(user.recovery_codes)


def test_sign_in_asks_for_the_code_and_each_code_works_once(db, app):
    add_user(db, "ann")
    c, _ = sign_in(app, "ann")
    secret, recovery = turn_on(c)
    # Right password, no code: asked for it, and that is not a failed sign-in.
    for _ in range(6):
        _, r = sign_in(app, "ann")
        assert r.status_code == 401 and r.json()["error"]["code"] == "two_factor_required"
    _, r = sign_in(app, "ann", password="wrong password", code=next_code(secret))
    assert r.json()["error"]["code"] == "invalid_credentials"
    _, r = sign_in(app, "ann", code="123")
    assert r.json()["error"]["code"] == "invalid_code"
    code = next_code(secret)
    c2, r = sign_in(app, "ann", code=code)
    assert r.status_code == 200, r.text
    assert c2.get("/api/auth/me").status_code == 200
    _, r = sign_in(app, "ann", code=code)  # seen once already
    assert r.json()["error"]["code"] == "invalid_code"
    # A recovery code, in any case and with or without the dash, once.
    _, r = sign_in(app, "ann", code=recovery[0].upper().replace("-", ""))
    assert r.status_code == 200, r.text
    _, r = sign_in(app, "ann", code=recovery[0])
    assert r.json()["error"]["code"] == "invalid_code"
    assert c.get("/api/auth/2fa").json()["recovery_codes_left"] == 9


def test_wrong_codes_pause_after_a_few(db, app):
    add_user(db, "ann")
    c, _ = sign_in(app, "ann")
    secret, _ = turn_on(c)
    wrong = "000000" if next_code(secret, -1) != "000000" and next_code(secret) != "000000" \
        and next_code(secret, 0) != "000000" else "999999"
    codes = [sign_in(app, "ann", code=wrong)[1].json()["error"]["code"] for _ in range(7)]
    assert codes[:5] == ["invalid_code"] * 5 and codes[-1] == "too_many_attempts"
    # Even the right code waits now.
    assert sign_in(app, "ann", code=next_code(secret))[1].status_code == 429


def test_turning_it_off_and_new_recovery_codes(db, app):
    add_user(db, "ann")
    c, _ = sign_in(app, "ann")
    secret, old = turn_on(c)
    r = c.post("/api/auth/2fa/recovery-codes", json={"password": PASSWORD, "code": next_code(secret)})
    assert r.status_code == 200
    new = r.json()["recovery_codes"]
    assert sign_in(app, "ann", code=old[1])[1].json()["error"]["code"] == "invalid_code"
    assert c.post("/api/auth/2fa/disable", json={"password": "wrong password", "code": new[0]}
                  ).json()["error"]["code"] == "invalid_credentials"
    assert c.post("/api/auth/2fa/disable", json={"password": PASSWORD, "code": "nonsense"}
                  ).json()["error"]["code"] == "invalid_code"
    r = c.post("/api/auth/2fa/disable", json={"password": PASSWORD, "code": new[0]})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert sign_in(app, "ann")[1].status_code == 200
    with db.sessions() as s:
        user = s.scalar(select(User).where(User.username == "ann"))
        assert user.totp_secret is None and user.recovery_codes is None


def test_being_asked_again_is_no_place_to_guess_the_password_or_a_code(db, app):
    """Turning two-step sign-in off, new recovery codes and a new password ask for the
    password again, the first two for a code as well. No wrong answer was counted: whoever
    sat at a browser left open, or held its cookie, had as many tries at either as they
    liked, which the sign-in page gives nobody."""
    add_user(db, "ann")
    c, _ = sign_in(app, "ann")
    secret, recovery = turn_on(c)
    right_now = {next_code(secret, offset) for offset in (-1, 0, 1, 2)}
    wrong = next(code for code in ("000000", "999999", "123456", "654321", "111111") if code not in right_now)

    def off(password=PASSWORD, code=wrong):
        r = c.post("/api/auth/2fa/disable", json={"password": password, "code": code})
        return r.status_code, r.json().get("error", {}).get("code")

    # Codes: five wrong ones, as on the sign-in page; then even the right one waits, here
    # and wherever else a code is asked for.
    assert [off() for _ in range(5)] == [(400, "invalid_code")] * 5
    assert [off() for _ in range(3)] == [(429, "too_many_attempts")] * 3
    assert off(code=next_code(secret)) == (429, "too_many_attempts")
    r = c.post("/api/auth/2fa/recovery-codes", json={"password": PASSWORD, "code": next_code(secret)})
    assert r.status_code == 429
    # Passwords: the limit for sign-ins (10 here), over everything that asks; five are used.
    new = {"current_password": "not the password", "new_password": "a brand new password"}
    assert [c.post("/api/auth/password", json=new).status_code for _ in range(5)] == [400] * 5
    assert [c.post("/api/auth/password", json=new).status_code for _ in range(3)] == [429] * 3
    assert c.post("/api/auth/password", json={**new, "current_password": PASSWORD}).status_code == 429
    assert off(password="not the password") == (429, "too_many_attempts")
    # Only someone signed in as ann can make these fail, so they do not keep her from signing
    # in, and what was refused did not add a row to the log each time.
    assert sign_in(app, "ann", code=next_code(secret))[1].status_code == 200
    with db.sessions() as s:
        asked = AuditEvent.action.in_(("auth.password", "auth.2fa_disable", "auth.2fa_recovery_codes"))
        outcomes = Counter(s.scalars(select(AuditEvent.outcome).where(asked)))
        assert outcomes["failure"] == 10 and outcomes["blocked"] <= 4 and set(outcomes) == {"failure", "blocked"}
        # A while later the right answers are taken again.
        s.execute(update(AuditEvent).values(created_at=utcnow() - timedelta(minutes=16)))
        s.commit()
    assert off(code=recovery[0]) == (200, None)  # (the newest code went on signing in)
    with db.sessions() as s:
        done = s.scalar(select(AuditEvent).where(AuditEvent.action == "auth.2fa_disable",
                                                 AuditEvent.outcome == "success"))
        assert done.username == "ann" and done.details == {} and done.target_type == ""

    # Turning it on: a code that does not match the secret just shown is a clock that is off,
    # not a guess, and is not counted; a wrong password is.
    add_user(db, "bob")
    b, _ = sign_in(app, "bob")
    setup = b.post("/api/auth/2fa/setup").json()["secret"]
    mismatch = next(code for code in ("000000", "999999", "123456") if code not in
                    {totp.code_at(setup, totp.step_now() + offset) for offset in (-1, 0, 1)})
    for _ in range(12):
        r = b.post("/api/auth/2fa/enable", json={"secret": setup, "code": mismatch, "password": PASSWORD})
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_code"
    with db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.username == "bob",
                                                                          AuditEvent.outcome == "failure")) == 0
    enable = {"secret": setup, "code": totp.code_at(setup, totp.step_now()), "password": "not the password"}
    assert [b.post("/api/auth/2fa/enable", json=enable).status_code for _ in range(12)] == [400] * 10 + [429] * 2


def test_a_code_typed_at_full_width_is_the_same_code(db, app):
    """A keyboard set to Chinese or Japanese types ０１２３４５ for 012345. Such a code, and
    anything else that passes for digits without being 0 to 9, was an error of the server."""
    add_user(db, "ann")
    c, _ = sign_in(app, "ann")
    secret, _ = turn_on(c)
    wide = next_code(secret).translate({ord(d): ord("０") + i for i, d in enumerate("0123456789")})
    assert wide != next_code(secret) and sign_in(app, "ann", code=wide)[1].status_code == 200
    for odd in ("²²²²²²", "①②③④⑤⑥", "12345６7"):
        r = sign_in(app, "ann", code=odd)[1]
        assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_code", odd


def test_api_tokens_cannot_change_it(db, app):
    add_user(db, "ann")
    c, _ = sign_in(app, "ann")
    token = c.post("/api/auth/tokens", json={"name": "script"}).json()["token"]
    script = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    assert script.post("/api/auth/2fa/setup").status_code == 403


def test_a_server_can_require_it(db, make_app, tree):
    app = make_app(two_factor="admins")
    add_user(db, "boss", admin=True)
    add_user(db, "ann")
    ann, _ = sign_in(app, "ann")
    assert ann.get("/api/locations").status_code == 200  # not an administrator
    boss, r = sign_in(app, "boss")
    assert r.status_code == 200
    me = boss.get("/api/auth/me").json()
    assert me["two_factor"] == {"enabled": False, "enabled_at": None, "recovery_codes_left": 0, "required": True}
    r = boss.get("/api/locations")
    assert r.status_code == 403 and r.json()["error"]["code"] == "two_factor_setup_required"
    assert boss.post("/api/auth/tokens", json={"name": "x"}).status_code == 403
    assert boss.get("/api/auth/sessions").status_code == 200
    secret, _ = turn_on(boss)
    assert boss.get("/api/locations").status_code == 200
    r = boss.post("/api/auth/2fa/disable", json={"password": PASSWORD, "code": next_code(secret)})
    assert r.json()["error"]["code"] == "two_factor_required"
    # "all" includes everyone.
    app_all = make_app(two_factor="all")
    ann2, _ = sign_in(app_all, "ann")
    assert ann2.get("/api/locations").json()["error"]["code"] == "two_factor_setup_required"


def test_signed_in_browsers_can_be_listed_and_signed_out(db, app):
    add_user(db, "ann")
    add_user(db, "boss", admin=True)
    phone, _ = sign_in(app, "ann", user_agent="Phone/1.0")
    laptop, _ = sign_in(app, "ann", user_agent="Laptop/2.0")
    tablet, _ = sign_in(app, "ann", user_agent="Tablet/3.0")
    items = laptop.get("/api/auth/sessions").json()["items"]
    assert sorted(i["user_agent"] for i in items) == ["Laptop/2.0", "Phone/1.0", "Tablet/3.0"]
    assert [i["user_agent"] for i in items if i["current"]] == ["Laptop/2.0"]
    assert all(i["last_seen_at"] and i["ip"] for i in items)
    phone_id = next(i["id"] for i in items if i["user_agent"] == "Phone/1.0")
    assert laptop.delete(f"/api/auth/sessions/{phone_id}").status_code == 204
    assert phone.get("/api/auth/me").status_code == 401
    assert laptop.post("/api/auth/sessions/end-others").json() == {"ended": 1}
    assert tablet.get("/api/auth/me").status_code == 401
    assert laptop.get("/api/auth/me").status_code == 200
    # Someone else's browser cannot be ended.
    other, _ = sign_in(app, "boss")
    own = other.get("/api/auth/sessions").json()["items"][0]["id"]
    assert laptop.delete(f"/api/auth/sessions/{own}").status_code == 404
    # An administrator can sign a user out everywhere, and reset their two-step sign-in.
    turn_on(laptop)
    ann_id = laptop.get("/api/auth/me").json()["user"]["id"]
    users = {u["username"]: u for u in other.get("/api/users").json()["items"]}
    assert users["ann"]["two_factor"] is True and users["boss"]["two_factor"] is False
    assert other.post(f"/api/users/{ann_id}/sign-out").json() == {"ended": 1}
    assert laptop.get("/api/auth/me").status_code == 401
    assert other.post(f"/api/users/{ann_id}/2fa/reset").json()["two_factor"] is False
    assert sign_in(app, "ann")[1].status_code == 200
    with db.sessions() as s:
        assert s.scalar(select(AuthSession).where(AuthSession.user_id == ann_id)) is not None


def test_the_command_line_can_turn_it_off(db, app, tmp_path, monkeypatch, capsys):
    from dirhive.cli import main
    from dirhive.models import AuditEvent

    add_user(db, "root2", admin=True)
    c, _ = sign_in(app, "root2")
    turn_on(c)
    monkeypatch.setenv("DIRHIVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DIRHIVE_DATABASE_URL", db.url_string())
    assert main(["reset-two-factor", "Root2"]) == 0
    assert "off for root2" in capsys.readouterr().out
    assert c.get("/api/auth/me").status_code == 401  # its sign-ins were ended too
    assert sign_in(app, "root2")[1].status_code == 200  # the password alone again
    with db.sessions() as s:
        event = s.scalar(select(AuditEvent).where(AuditEvent.action == "user.2fa_reset"))
        assert event.details["via"] == "cli"
    assert main(["reset-two-factor", "root2"]) == 0
    assert "not on" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="no user"):
        main(["reset-two-factor", "nobody"])


def test_last_seen_is_updated_now_and_then(db, app, monkeypatch):
    from datetime import timedelta

    from dirhive.api import deps
    from dirhive.types import utcnow

    add_user(db, "ann")
    c, _ = sign_in(app, "ann")
    with db.sessions() as s:
        row = s.scalar(select(AuthSession))
        first = row.last_seen_at
        row.last_seen_at = utcnow() - timedelta(minutes=10)
        s.commit()
    c.get("/api/auth/me")
    with db.sessions() as s:
        assert s.scalar(select(AuthSession)).last_seen_at >= first
    monkeypatch.setattr(deps, "_SEEN_EVERY", timedelta(days=1))
    with db.sessions() as s:
        before = s.scalar(select(AuthSession)).last_seen_at
    c.get("/api/auth/me")
    with db.sessions() as s:
        assert s.scalar(select(AuthSession)).last_seen_at == before
