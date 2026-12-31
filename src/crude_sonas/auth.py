"""Sonas login over DDP — a customised Meteor accounts-password flow.

Sonas renames the password field to ``fpPassword`` (same ``{digest, algorithm}``
value) and requires a non-empty ``fpIds`` device fingerprint. A password login
from a fingerprint and location the server does not trust is refused with a
``verification-error`` and an email to the account. The email held a link, and
once it was opened password logins from there succeeded; the web app has since
come to ask for a code from it, which this module cannot pass on. A resume is not
checked this way. See ``docs/sonas.md`` §3 for what was observed and the one-time
setup.
"""

from __future__ import annotations

from crude_sonas.client import ddp_call, error_code


def sonas_login(conn, user: str, digest: str, fingerprint: str) -> dict:
    """Full login with the SHA-256 password digest and the device fingerprint.

    Raises a RuntimeError with actionable guidance when the server demands device
    verification or rejects the fingerprint.
    """
    userfield = {"email": user} if "@" in user else {"username": user}
    try:
        return ddp_call(conn, "login", [{
            "user": userfield,
            "fpPassword": {"digest": digest, "algorithm": "sha-256"},
            "fpIds": [fingerprint],
        }])
    except RuntimeError as e:
        detail = e.args[0] if e.args and isinstance(e.args[0], dict) else {}
        text = str(e).lower()
        if detail.get("error") == "verification-error" or "verification" in text \
                or "verify this" in text or "sent you an email" in text:
            # Sonas's own sentence says whether it sent, re-sent or held back the
            # email and how long it holds, so it is passed on, not paraphrased.
            said = (detail.get("reason") or "").strip()
            raise RuntimeError(
                "Sonas refused this login until it is verified by email"
                + (f' ("{said}")' if said else "") + ". "
                + ("crude cannot send Sonas a code yet. If the email has a link as well, "
                   "open that once and re-run" if "code" in said.lower() else
                   "Open the newest link sent to the account's address once, then re-run")
                + "; later logins from this machine and network then pass. "
                "See docs/sonas.md §3.")
        if "fingerprint" in text:
            raise RuntimeError(
                "Login rejected: set a non-empty [sonas] fingerprint in config.toml. "
                "See docs/sonas.md.")
        raise


# The refusals of a resume that say nothing about the token: the rate limiter's, and
# Meteor's for an error of the server's own.
NOT_THE_TOKEN = ("too-many-requests", 500)


def sonas_resume(conn, token: str):
    """Resume a session from a cached Meteor token; None if Sonas refuses the token.

    The caller answers None with a password login, which can cost a verification
    email. So what is known to say nothing about the token is raised: a rate limit
    that did not lift, an error of the server's own, a lost connection. Any other
    refusal is taken for the token's, since the one an ended session gets has not
    been recorded.
    """
    if not token:
        return None
    try:
        return ddp_call(conn, "login", [{"resume": token}])
    except RuntimeError as e:
        if error_code(e) in NOT_THE_TOKEN:
            raise
        return None
