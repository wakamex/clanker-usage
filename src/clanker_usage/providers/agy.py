"""Antigravity quota, read with the Google login the Antigravity CLI (agy) already holds."""

import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path

from .. import cache as files, http, oauth, paths, wincred
from . import google

NAME = "agy"
LABEL = "Antigravity"
PACKAGE = "agy-usage"
DESCRIPTION = "Read Antigravity quota with the Google login the Antigravity CLI already holds."
BASE_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal"
INTERVAL = 300
KEEP = frozenset({"id", "name", "displayName", "bucketId", "window", "disabled"})
# The quota service leaves out the Gemini group for clients older than the current agy release,
# so requests carry the installed agy version, or this one when agy is missing.
FALLBACK_VERSION = "1.4.0"
# agy keeps its login in the system keyring when there is one: on Windows, in Credential Manager.
# agy 1.5 signs in to the unified entry, and still uses a login made before it under gemini:antigravity.
CREDENTIALS = ("gemini:antigravity-unified", "gemini:antigravity")
WINDOWS = {"5h": ("5-hour", 5 * 3600), "weekly": ("weekly", 7 * 86400)}


def token_file():
    return Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def agy_binary():
    return paths.executable("agy")


@cache
def _version_at(path, _mtime_ns):
    try:
        result = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\d+\.\d+\.\d+", result.stdout)
    return match.group(0) if match else None


def user_agent():
    binary = agy_binary()
    try:
        version = _version_at(str(binary), binary.stat().st_mtime_ns) if binary else None
    except OSError:
        version = None
    return f"antigravity/cli/{version or FALLBACK_VERSION} (aidev_client; os_type=linux; arch=amd64)"


class TokenFile:
    """agy's login in a token file, where agy keeps it when the system has no keyring."""

    def __init__(self, path):
        self.path = Path(path)

    def __str__(self):
        return str(self.path)

    def read(self):
        return files.read_json(self.path)

    def write(self, data):
        files.write_json(self.path, data)


class Credential:
    """agy's login in Windows Credential Manager, as JSON in the credential's secret."""

    def __init__(self, target):
        self.target = target

    def __str__(self):
        return f"the Windows credential {self.target}"

    def read(self):
        found = wincred.read(self.target)
        try:
            data = json.loads(found[1]) if found else None
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def write(self, data):
        found = wincred.read(self.target)
        user = (found[0] if found else None) or self.target.partition(":")[2]
        wincred.write(self.target, user, json.dumps(data, separators=(",", ":")).encode())


def read_login(path=None):
    """Where agy keeps its login, and the login: a Windows credential in CREDENTIALS order, else the token file.

    A path other than agy's own token file is read as a token file.
    """
    if path is None or wincred.AVAILABLE and Path(path) == token_file():
        stores = [Credential(target) for target in CREDENTIALS] if wincred.AVAILABLE else []
        stores.append(TokenFile(token_file()))
    else:
        stores = [TokenFile(path)]
    for store in stores:
        auth = store.read()
        if auth:
            return store, auth
    raise RuntimeError(f"Antigravity is not signed in: no login in {' or '.join(map(str, stores))}")


def token_payload(auth):
    payload = auth.get("token")
    return payload if isinstance(payload, dict) else auth


def identity(auth):
    payload = token_payload(auth)
    return payload.get("access_token"), payload.get("refresh_token") or auth.get("refresh_token")


def account(path=None):
    """A one-way fingerprint of the Google account, by default from agy's own login.

    Since about 2026-10-23 agy keeps the account's email instead of its id token. A login with
    neither names no account: the refresh token changes when it rotates, and a fingerprint of it would
    show the same login as a second account, so such a login is a failed read.
    """
    store, auth = read_login(path)
    if not auth.get("id_token") and not auth.get("id_token_email"):
        raise RuntimeError(f"No id token or email in {store}, so the Antigravity account is unknown")
    return google.account_id(auth.get("id_token"), auth.get("id_token_email"))


def client_candidates():
    """The OAuth client ids and secrets compiled into agy, newest first."""
    binary = agy_binary()
    if not binary:
        raise RuntimeError("The Antigravity token expired and agy, which holds its OAuth client, was not found")
    try:
        data = binary.read_bytes()
    except OSError:
        raise RuntimeError(f"The Antigravity token expired and {binary} could not be read") from None
    ids = [match.group(0).decode() for match in re.finditer(rb"\d+-[a-z0-9]+\.apps\.googleusercontent\.com", data)]
    secrets = [match.group(0).decode() for match in re.finditer(re.escape(b"GO" + b"CSPX-") + rb"[A-Za-z0-9_-]{28}", data)]
    candidates = list(dict.fromkeys((client, secret) for client in reversed(ids) for secret in secrets))
    if not candidates:
        raise RuntimeError("The Antigravity token expired and agy holds no OAuth client")
    return candidates


def refresh(store, auth):
    """Renew the access token, unless agy already renewed it, and save it where agy keeps it."""
    expected = identity(auth)
    refresh_token = expected[1]
    if not isinstance(refresh_token, str) or not refresh_token:
        raise RuntimeError(f"No refresh token in {store}")
    for client_id, secret in client_candidates():
        try:
            result = oauth.google_refresh(refresh_token, client_id, secret)
            break
        except http.StatusError as exc:
            if exc.code not in (400, 401):
                raise
            latest = store.read()
            if latest and identity(latest) != expected:
                return latest
    else:
        raise RuntimeError("Google rejected the Antigravity refresh token with every OAuth client agy holds")
    payload = dict(token_payload(auth))
    payload.update(access_token=result["access_token"], token_type=result.get("token_type", payload.get("token_type", "Bearer")))
    if result.get("refresh_token"):
        payload["refresh_token"] = result["refresh_token"]
    expiry = datetime.now(timezone.utc) + timedelta(seconds=int(result.get("expires_in", 3600)))
    payload["expiry"] = expiry.isoformat().replace("+00:00", "Z")
    updated = {**auth, "token": payload} if isinstance(auth.get("token"), dict) else {**auth, **payload}
    latest = store.read()
    if latest is not None and identity(latest) != expected:
        return latest
    store.write(updated)
    return updated


def expires_soon(auth):
    try:
        expiry = datetime.fromisoformat(token_payload(auth)["expiry"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError):
        return False
    return (expiry - datetime.now(timezone.utc)).total_seconds() < 60


def login(force=False):
    """A current access token and the login it came from, renewed when it is about to expire."""
    store, auth = read_login()
    if force or expires_soon(auth):
        auth = refresh(store, auth)
    token = token_payload(auth).get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError(f"No access token in {store}")
    return token, auth


def access_token(force=False):
    return login(force)[0]


def request_headers(auth):
    """agy's request headers for this login.

    A consumer login made by agy 1.5 (one that holds the aicode scope) gets no project from
    loadCodeAssist, and no Gemini or Claude groups in the quota summary, unless the request names the
    consumer account track. Other account tracks are left as before, since their values are unknown.
    """
    headers = {"User-Agent": user_agent()}
    if auth.get("auth_method") == "consumer":
        headers["X-Aicode-Account-Track"] = "consumer"
    return headers


def fetch():
    """The plan tiers of loadCodeAssist and the quota summary; the project id is left out."""
    token, auth = login()
    for attempt in range(2):
        headers = request_headers(auth)
        try:
            load = google.code_assist(BASE_URL, "loadCodeAssist", {"metadata": {"ideType": "ANTIGRAVITY"}}, token, headers)
            project = load.get("cloudaicompanionProject")
            if not project:
                raise RuntimeError("loadCodeAssist returned no Antigravity project")
            summary = google.code_assist(BASE_URL, "retrieveUserQuotaSummary", {"project": project}, token, headers)
            return {"load": google.tiers(load), "summary": summary}
        except http.StatusError as exc:
            if exc.code not in (401, 403) or attempt:
                raise
            token, auth = login(force=True)


def normalize(payload):
    """One window per bucket of each quota group, scoped to the group's models."""
    groups = (payload.get("summary") or {}).get("groups")
    if not isinstance(groups, list):
        raise ValueError("Invalid quota summary: groups must be a list")
    windows, disabled = [], []
    for group in groups:
        buckets = group.get("buckets") if isinstance(group, dict) else None
        if not isinstance(buckets, list):
            raise ValueError("Invalid quota summary: group buckets must be a list")
        scope = str(group.get("displayName") or "Quota")
        if scope.lower().endswith(" models"):
            scope = scope[:-len(" models")]
        for bucket in buckets:
            if not isinstance(bucket, dict):
                raise ValueError("Invalid quota summary: each bucket must be an object")
            window = bucket.get("window")
            name, seconds = WINDOWS.get(window, (str(window or bucket.get("bucketId") or "quota"), None))
            if bucket.get("disabled"):
                disabled.append(f"{scope} {name}")
                continue
            if "remainingFraction" not in bucket:
                continue
            windows.append({"name": name, "seconds": seconds, "scope": scope,
                            "used_pct": round(100 - google.fraction(bucket["remainingFraction"]) * 100, 6),
                            "resets_at": google.iso(bucket.get("resetTime"))})
    return {"plan": google.plan(payload.get("load") or {}), "windows": windows,
            "details": {"disabled": disabled} if disabled else {}}
