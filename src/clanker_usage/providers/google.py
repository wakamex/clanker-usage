"""What Gemini CLI and Antigravity share: Google's Code Assist API and Google account ids."""

import base64
import hashlib
import json
from datetime import timezone, datetime

from .. import http


def account_id(id_token, email=None, fallback=None):
    """A one-way fingerprint of the Google account.

    It comes from the subject of an OpenID token, else from the account's email, else from fallback,
    such as a refresh token. A refresh token changes when it rotates, so it is only the last resort.
    """
    try:
        subject = json.loads(base64.urlsafe_b64decode(id_token.split(".")[1] + "=="))["sub"]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        subject = None
    if not subject and isinstance(email, str) and email.strip():
        subject = "email:" + email.strip().lower()
    source = subject or fallback
    if not isinstance(source, str) or not source:
        raise RuntimeError("Google credentials name no account: no id token, email or refresh token")
    return hashlib.sha256(source.encode()).hexdigest()[:16]


def code_assist(base_url, method, payload, access_token, headers=None):
    headers = {**(headers or {}), "Authorization": "Bearer " + access_token}
    result = http.request_json(f"{base_url}:{method}", headers, payload)
    if not isinstance(result, dict):
        raise ValueError(f"Code Assist {method} returned an unexpected response")
    return result


def tiers(load):
    """The plan tiers of a loadCodeAssist response, keeping only their ids and names."""
    return {key: {field: tier.get(field) for field in ("id", "name") if field in tier}
            for key in ("currentTier", "paidTier") if isinstance(tier := load.get(key), dict)}


def plan(load):
    """The paid tier, else the current one, as "name (id)".

    Tiers can share a name: Google's $100 and $200 Ultra tiers are both named "Google AI Ultra", and
    only the id, such as g1-ultra-lite-tier for the $100 one, tells them apart.
    """
    for key in ("paidTier", "currentTier"):
        tier = load.get(key) or {}
        name, tier_id = tier.get("name"), tier.get("id")
        if isinstance(name, str) and name:
            return f"{name} ({tier_id})" if isinstance(tier_id, str) and tier_id else name
    return None


def fraction(value):
    """A remaining fraction from 0 to 1. Google can report a full bucket as slightly over 1."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 1.01:
        raise ValueError("Invalid quota response: remaining fraction must be between 0 and 1")
    return min(value, 1)


def iso(value):
    """An ISO 8601 UTC time from the API's reset time, or None."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise ValueError("Invalid quota response: malformed reset time") from None
    if parsed.tzinfo is None:
        raise ValueError("Invalid quota response: reset time without a time zone")
    return parsed.astimezone(timezone.utc).isoformat()
