"""Aqara Open Cloud API client.

Talks directly to the developer-platform REST API at:

    https://open-usa.aqara.com/v3.0/open/api    (US region, default)
    https://open-cn.aqara.com/v3.0/open/api     (CN)
    https://open-ger.aqara.com/v3.0/open/api    (EU)
    https://open-ru.aqara.com/v3.0/open/api     (RU)
    https://open-kr.aqara.com/v3.0/open/api     (KR)

Authentication requires four credentials, obtained by registering a developer
app at https://developer.aqara.com :

    AQARA_OPEN_APP_ID         — application id
    AQARA_OPEN_APP_KEY        — app key (used to sign requests)
    AQARA_OPEN_KEY_ID         — per-key identifier
    AQARA_OPEN_ACCESS_TOKEN   — OAuth-issued user access token
    AQARA_OPEN_REFRESH_TOKEN  — OAuth refresh token (for renewal)
    AQARA_OPEN_REGION         — usa | cn | eu | ru | kr  (default: usa)

The CLI reads both upper-case and lower-case variants for compatibility with
ad-hoc shell setups.

Signature algorithm (per Aqara's apiIntroduction/signGenerationRules):

    Sign = MD5(lower(
        "Accesstoken={AccessToken}&Appid={AppID}&Keyid={KeyID}&Nonce={Nonce}&Time={Time}"
        + AppKey
    ))

Accesstoken is omitted from the signature base for calls that don't require it
(e.g. the refresh-token call itself).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets as _secrets
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from . import redaction

REGION_DOMAINS = {
    "usa": "open-usa.aqara.com",
    "cn":  "open-cn.aqara.com",
    "eu":  "open-ger.aqara.com",
    "ru":  "open-ru.aqara.com",
    "kr":  "open-kr.aqara.com",
}

# Aqara API error codes that indicate the AccessToken has expired or is
# otherwise invalid. Triggers an auto-refresh attempt.
EXPIRED_TOKEN_CODES = {108, 109, 110, 111}
EXPIRED_TOKEN_MSG_FRAGMENTS = (
    "token expire", "token invalid", "accesstoken expir",
    "accesstoken invalid", "auth fail",
)

ENV_KEYS = (
    "AQARA_OPEN_APP_ID",
    "AQARA_OPEN_APP_KEY",
    "AQARA_OPEN_KEY_ID",
    "AQARA_OPEN_ACCESS_TOKEN",
    "AQARA_OPEN_REFRESH_TOKEN",
    "AQARA_OPEN_REGION",
)

# Mapping from env-var name to credentials.json key.
ENV_TO_CRED = {
    "AQARA_OPEN_APP_ID":         "app_id",
    "AQARA_OPEN_APP_KEY":        "app_key",
    "AQARA_OPEN_KEY_ID":         "key_id",
    "AQARA_OPEN_ACCESS_TOKEN":   "access_token",
    "AQARA_OPEN_REFRESH_TOKEN":  "refresh_token",
    "AQARA_OPEN_REGION":         "region",
}


class AqaraError(RuntimeError):
    """Raised for missing config or failed API requests."""

    def __init__(self, message: str, *, code: object = None):
        super().__init__(redaction.redact_text(message))
        self.code = code if type(code) is int else None


class AqaraHTTPError(AqaraError):
    summary = "Aqara HTTP request failed"

    def __init__(self, status: int):
        super().__init__(f"{self.summary} (HTTP {status})", code=status)


def _load_env() -> dict[str, str]:
    """Prefer a persisted token pair and keep environment precedence for app settings."""
    from . import config as _config

    creds_file = _config.load_credentials()
    env: dict[str, str] = {}
    have_file_pair = all(creds_file.get(name) for name in ("access_token", "refresh_token"))
    for k, name in ENV_TO_CRED.items():
        upper = os.environ.get(k)
        lower = os.environ.get(k.lower())
        stored = creds_file.get(name)
        if redaction.secret_key(name):
            redaction.remember(upper, lower, stored, private=name == "app_key")
        if have_file_pair and name in ("access_token", "refresh_token"):
            env[k] = stored
        elif value := upper or lower or stored:
            env[k] = value
    return env


def _endpoint(region: str) -> str:
    domain = REGION_DOMAINS.get(region.lower())
    if not domain:
        raise AqaraError(
            f"unknown region {region!r}; expected one of {sorted(REGION_DOMAINS)}"
        )
    return f"https://{domain}/v3.0/open/api"


def _sign(
    access_token: str, app_id: str, key_id: str, nonce: str, ts: str, app_key: str,
) -> str:
    parts: list[str] = []
    if access_token:
        parts.append(f"Accesstoken={access_token}")
    parts.extend([
        f"Appid={app_id}",
        f"Keyid={key_id}",
        f"Nonce={nonce}",
        f"Time={ts}",
    ])
    base = "&".join(parts) + app_key
    return hashlib.md5(base.lower().encode("utf-8")).hexdigest()


def _raw_call(
    intent: str,
    data: dict[str, Any] | None,
    env: dict[str, str],
    *,
    verbose: bool,
) -> dict:
    """Single Open API call without retry — used by both call() and refresh()."""
    app_id = env["AQARA_OPEN_APP_ID"]
    key_id = env["AQARA_OPEN_KEY_ID"]
    app_key = env["AQARA_OPEN_APP_KEY"]
    access_token = env.get("AQARA_OPEN_ACCESS_TOKEN", "")
    region = env.get("AQARA_OPEN_REGION", "usa")

    ts = str(int(time.time() * 1000))
    nonce = _secrets.token_hex(8)
    sign = _sign(access_token, app_id, key_id, nonce, ts, app_key)
    redaction.remember(sign, private=True)
    headers = {
        "Content-Type": "application/json",
        "Appid": app_id,
        "Keyid": key_id,
        "Time": ts,
        "Nonce": nonce,
        "Sign": sign,
    }
    if access_token:
        headers["Accesstoken"] = access_token

    body = {"intent": intent, "data": data or {}}
    body_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")

    redaction.observe(data)
    url = _endpoint(region)
    if verbose:
        print(
            f"POST {url}\n"
            f"  intent={redaction.redact_text(intent)}  data={redaction.dumps(data)}\n"
            f"  app_id={redaction.redact_text(app_id)}  key_id={redaction.redact_text(key_id)}  ts={ts}  "
            f"has_token={bool(access_token)}",
            file=sys.stderr,
        )

    req = Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read())
    except HTTPError as exc:
        raise AqaraHTTPError(exc.code) from None
    except OSError:
        raise AqaraError("could not reach Aqara") from None
    except (ValueError, UnicodeError):
        raise AqaraError("Aqara returned an invalid JSON response") from None
    if not isinstance(payload, dict):
        raise AqaraError("Aqara returned an unexpected response")
    redaction.observe(payload)
    return payload


def _is_token_expired(resp: dict) -> bool:
    code = resp.get("code")
    if type(code) is int and code in EXPIRED_TOKEN_CODES:
        return True
    msg = " ".join(
        value.lower() for key in ("message", "msgDetails")
        if isinstance(value := resp.get(key), str)
    )
    return any(frag in msg for frag in EXPIRED_TOKEN_MSG_FRAGMENTS)


@redaction.ensure_scope()
def refresh_access_token(*, verbose: bool = False) -> dict:
    """Refresh the access token and persist the effective token pair."""
    from . import config as _config

    env = _load_env()
    rt = env.get("AQARA_OPEN_REFRESH_TOKEN")
    if not rt:
        raise AqaraError("no refresh token configured")
    if not all(env.get(k) for k in ("AQARA_OPEN_APP_ID", "AQARA_OPEN_APP_KEY", "AQARA_OPEN_KEY_ID")):
        raise AqaraError("missing Aqara developer app credentials")
    if env.get("AQARA_OPEN_REGION", "usa").lower() not in REGION_DOMAINS:
        raise AqaraError("unknown Aqara region")
    env["AQARA_OPEN_ACCESS_TOKEN"] = ""
    resp = _raw_call(
        "config.auth.refreshToken", {"refreshToken": rt}, env, verbose=verbose,
    )
    if resp.get("code") != 0:
        raise AqaraError("Aqara rejected the refresh request", code=resp.get("code"))
    result = resp.get("result")
    new_at = result.get("accessToken") if isinstance(result, dict) else None
    if not isinstance(new_at, str) or not new_at:
        raise AqaraError("Aqara refresh response omitted the access token")
    candidate = result.get("refreshToken")
    new_rt = candidate if isinstance(candidate, str) and candidate else rt
    try:
        _config.update_credentials(
            access_token=new_at,
            refresh_token=new_rt,
            open_id=result.get("openId"),
        )
    except OSError:
        raise AqaraError("could not save refreshed tokens") from None
    return resp


@redaction.ensure_scope()
def call(
    intent: str,
    data: dict[str, Any] | None = None,
    *,
    verbose: bool = False,
    _retry: bool = True,
) -> dict:
    """Make an Aqara Open API call.

    On expired-token responses, auto-refresh once (if a refresh_token is
    available) and retry the same call.
    """
    env = _load_env()
    for required in ("AQARA_OPEN_APP_ID", "AQARA_OPEN_APP_KEY", "AQARA_OPEN_KEY_ID"):
        if not env.get(required):
            raise AqaraError(
                f"missing {required} — register a developer app at "
                "https://developer.aqara.com and export the credentials as env vars"
            )

    resp = _raw_call(intent, data, env, verbose=verbose)

    if (
        _retry and not intent.startswith("config.auth.")
        and _is_token_expired(resp) and env.get("AQARA_OPEN_REFRESH_TOKEN")
    ):
        if verbose:
            print("  token expired; refreshing...", file=sys.stderr)
        try:
            refresh_access_token(verbose=verbose)
        except AqaraError as exc:
            if verbose:
                print(f"  refresh failed: {exc}", file=sys.stderr)
            return resp
        return call(intent, data, verbose=verbose, _retry=False)

    return resp


@redaction.ensure_scope()
def ensure_ok(resp: dict, action: str = "call") -> dict:
    """Raise AqaraError if ``resp`` has a non-zero code; otherwise return it."""
    redaction.observe(resp)
    code = resp.get("code")
    if code != 0:
        _load_env()
        msg = resp.get("msgDetails") or resp.get("message") or "(no message)"
        raise AqaraError(f"{action} failed: code={code} msg={redaction.redact(msg)!r}", code=code)
    return resp


@redaction.ensure_scope()
def _checked_call(intent, data, action, *, verbose):
    return ensure_ok(call(intent, data, verbose=verbose), action)


# ---------------------------------------------------------------------------
# Typed wrappers
# ---------------------------------------------------------------------------

def request_auth_code(
    account: str,
    *,
    account_type: int = 0,
    validity: str = "30d",
    verbose: bool = False,
) -> dict:
    """Step 1 of the two-step token bootstrap.

    Calls ``config.auth.getAuthCode``: Aqara emails (or SMSes) a one-time
    verification code to ``account``.

    ``account_type``:
        0 = email (default)
        1 = phone (China)
        2 = phone (international)

    ``validity`` is the requested access-token lifetime returned by the
    follow-up ``getToken`` call. Aqara documents values like ``1h``, ``7d``,
    ``30d``.

    This call requires AppId/AppKey/KeyId to be set but does NOT require an
    existing access token.
    """
    return _checked_call(
        "config.auth.getAuthCode",
        {"account": account, "accountType": account_type, "accessTokenValidity": validity},
        "request_auth_code",
        verbose=verbose,
    )


def exchange_auth_code(
    account: str,
    auth_code: str,
    *,
    account_type: int = 0,
    verbose: bool = False,
) -> dict:
    """Step 2 of the two-step token bootstrap.

    Calls ``config.auth.getToken`` with the code from ``request_auth_code``.
    Returns ``{accessToken, refreshToken, expiresIn, openId}`` in
    ``result``.

    The caller is responsible for persisting the returned tokens (export
    them, write to a secret manager, etc.).
    """
    return _checked_call(
        "config.auth.getToken",
        {"authCode": auth_code, "account": account, "accountType": account_type},
        "exchange_auth_code",
        verbose=verbose,
    )


def query_homes(*, verbose: bool = False) -> list[dict]:
    """List top-level positions (homes)."""
    resp = _checked_call(
        "query.position.info", {"pageNum": 1, "pageSize": 50},
        "query_homes",
        verbose=verbose,
    )
    return (resp.get("result") or {}).get("data") or []


def query_rooms(home_position_id: str, *, verbose: bool = False) -> list[dict]:
    """List rooms (sub-positions) under a given home."""
    resp = _checked_call(
        "query.position.info",
        {"parentPositionId": home_position_id, "pageNum": 1, "pageSize": 200},
        "query_rooms",
        verbose=verbose,
    )
    return (resp.get("result") or {}).get("data") or []


def query_devices(*, verbose: bool = False) -> list[dict]:
    """List every device the credentials can see (across all homes)."""
    resp = _checked_call("query.device.info", {}, "query_devices", verbose=verbose)
    return (resp.get("result") or {}).get("data") or []


def query_device_status(did: str, *, verbose: bool = False) -> list[dict]:
    """Query the current status of a device by ``did``."""
    resp = _checked_call(
        "query.resource.value", {"resources": [{"subjectId": did}]},
        "query_device_status",
        verbose=verbose,
    )
    return (resp.get("result") or []) if isinstance(resp.get("result"), list) else []


def rename_device(did: str, name: str, *, verbose: bool = False) -> dict:
    """Rename an Aqara device (intent: ``config.device.name``)."""
    return _checked_call(
        "config.device.name", {"did": did, "name": name},
        "rename_device",
        verbose=verbose,
    )


def move_device(did: str, position_id: str, *, verbose: bool = False) -> dict:
    """Move a device to a different position/room.

    The ``config.device.position`` intent expects a ``dids`` ARRAY, not a
    singular ``did``. Calling with ``did`` returns ``code=302, msg='Param
    not valid: dids 不能为空'``.
    """
    return _checked_call(
        "config.device.position",
        {"dids": [did], "positionId": position_id},
        "move_device",
        verbose=verbose,
    )


def rename_position(position_id: str, name: str, *, verbose: bool = False) -> dict:
    """Rename a position (home or room).

    Uses ``config.position.update`` — the seemingly-named
    ``config.position.name`` intent returns 403 in practice.
    """
    return _checked_call(
        "config.position.update",
        {"positionId": position_id, "positionName": name},
        "rename_position",
        verbose=verbose,
    )


def create_position(name: str, parent_position_id: str, *, verbose: bool = False) -> dict:
    """Create a new room under ``parent_position_id`` (typically a home id)."""
    return _checked_call(
        "config.position.create",
        {"positionName": name, "parentPositionId": parent_position_id},
        "create_position",
        verbose=verbose,
    )


def delete_position(position_id: str, *, verbose: bool = False) -> dict:
    """Delete a position. The API typically refuses if devices are still
    associated; move them out first.

    Note: ``config.position.delete`` takes singular ``positionId``. Calling
    with the natural-looking plural ``positionIds: [list]`` returns 302.
    """
    return _checked_call(
        "config.position.delete", {"positionId": position_id},
        "delete_position",
        verbose=verbose,
    )


def query_scenes(*, verbose: bool = False) -> list[dict]:
    """List scenes."""
    resp = _checked_call(
        "query.scene.listByPositionId", {"positionId": ""},
        "query_scenes",
        verbose=verbose,
    )
    return (resp.get("result") or {}).get("data") or []


def run_scene(scene_id: str, *, verbose: bool = False) -> dict:
    return _checked_call(
        "config.scene.run", {"sceneId": scene_id},
        "run_scene",
        verbose=verbose,
    )
