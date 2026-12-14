"""Password signups must confirm their email before using the app.

Static checks in the style of the other tests here: importing server.py
wants Mongo, Stripe and OpenAI credentials, so we read the source.
"""
import pathlib

SRC = (pathlib.Path(__file__).resolve().parents[1] / "server.py").read_text(encoding="utf-8")


def _body(start_marker: str, end_marker: str) -> str:
    start = SRC.index(start_marker)
    return SRC[start:SRC.index(end_marker, start)]


def test_register_starts_unverified_and_sends_the_link():
    body = _body("async def register(", "return TokenResponse(")
    assert '"email_verified": False' in body
    assert "await issue_email_verification(" in body
    # The welcome email waits until they verify.
    assert "welcome_email_html" not in body


def test_gate_blocks_only_explicit_false_outside_exempt_paths():
    body = _body("async def get_current_user(", "except jwt.ExpiredSignatureError")
    assert 'user.get("email_verified") is False' in body
    assert "EMAIL_VERIFICATION_EXEMPT_PATHS" in body
    assert "status_code=403" in body


def test_exempt_paths_let_an_unverified_user_see_themselves_and_resend():
    exempt = _body("EMAIL_VERIFICATION_EXEMPT_PATHS = {", "}")
    assert '"/api/auth/me"' in exempt
    assert '"/api/auth/verify/resend"' in exempt


def test_resend_route_is_declared_before_the_token_route():
    # Otherwise POST /auth/verify/resend would be treated as a token.
    assert SRC.index('@api_router.post("/auth/verify/resend")') < SRC.index(
        '@api_router.post("/auth/verify/{token}"'
    )


def test_get_on_the_link_never_verifies():
    body = _body("async def verify_email_confirm(", "@api_router.post(\"/auth/verify/{token}\"")
    assert "update_one" not in body
