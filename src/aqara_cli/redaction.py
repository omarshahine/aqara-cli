"""Keep credentials out of CLI output while retaining raw values for API calls."""

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import quote, quote_plus

MASK = "[redacted]"
_TOKEN_KEYS = {
    "accesstoken", "refreshtoken", "aqaraopenaccesstoken", "aqaraopenrefreshtoken",
}
_PRIVATE_KEYS = {"appkey", "clientsecret", "sign", "signature", "aqaraopenappkey", "authcode"}
_INLINE = re.compile(
    # Look ahead so a malformed value cannot hide a later credential assignment.
    r"""(?i)(?<![\w-])(?=(?P<key>(?:aqara_open_)?"""
    r"""(?:access[_-]?token|refresh[_-]?token|app[_-]?key)|"""
    r"""client[_-]?secret|auth[_-]?code|signature|sign)["']?\s*[:=]\s*"""
    r"""(?:"((?:\\[\s\S]|[^"\\])*)"|"""
    # Accept shell apostrophe splices and repr-style escapes. A final backslash
    # can also be literal when there is no later closing apostrophe.
    r"""'((?:'\\''|\\'|\\(?!')|[^'\\])*(?:\\(?='(?:[,;>&}\]]|\s*\Z)))?)'(?!\\'')|"""
    # With no closing quote, stop at a field separator or the next assignment.
    r"""["']([^,;>&}\]]*?)(?=[,;>&}\]]|\s+["']?[\w-]+["']?\s*[:=]|\Z)|"""
    r"""([^\s,;>&}\]]+)))"""
)
_known: ContextVar[dict[str, bool] | None] = ContextVar("known_credentials", default=None)


@contextmanager
def scope():
    token = _known.set({})
    try:
        yield
    finally:
        _known.reset(token)


@contextmanager
def ensure_scope():
    """Reuse the caller's scope or create one for a standalone operation."""
    if _known.get() is None:
        with scope():
            yield
    else:
        yield


def _normalize(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def secret_key(key: str) -> bool:
    return _normalize(key) in _TOKEN_KEYS | _PRIVATE_KEYS


def remember(*values: object, private: bool = False) -> None:
    known = _known.get()
    if known is None:
        return
    updates = {
        variant: private or known.get(variant, False)
        for value in values
        if isinstance(value, str) and value and value != MASK
        for variant in (value, quote(value, safe=""), quote_plus(value))
        if variant not in known or (private and not known[variant])
    }
    if updates:
        # Copied contexts can inherit a scope without sharing later updates.
        _known.set(known | updates)


def observe(value: object, *, secret: bool = False, private: bool = False) -> None:
    """Find credentials before rendering any part of a payload."""
    if isinstance(value, dict):
        for key, item in value.items():
            name = _normalize(str(key))
            observe(item, secret=secret or name in _TOKEN_KEYS,
                    private=private or name in _PRIVATE_KEYS)
    elif isinstance(value, (list, tuple)):
        for item in value:
            observe(item, secret=secret, private=private)
    elif secret or private:
        if isinstance(value, str) or type(value) in (int, float):
            remember(str(value), private=private)
    elif isinstance(value, str):
        for match in _INLINE.finditer(value):
            remember(*match.groups()[1:], private=_normalize(match["key"]) in _PRIVATE_KEYS)


def redact_text(value: str, *, allow_tokens: bool = False) -> str:
    observe(value)
    known = _known.get() or {}
    patterns = [re.escape(item) for item, private in sorted(
        known.items(), key=lambda entry: len(entry[0]), reverse=True
    ) if private or not allow_tokens]
    if patterns:
        value = re.sub("|".join(patterns), lambda _: MASK, value)
    return value


def redact(value):
    observe(value)
    return _redact(value)


def _redact(value):
    if isinstance(value, dict):
        return {
            redact_text(str(key)): (
                MASK if secret_key(str(key)) and item is not None and not isinstance(item, bool)
                else _redact(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    if type(value) in (int, float) and str(value) in (_known.get() or {}):
        return MASK
    return value


def dumps(value, **kwargs) -> str:
    return json.dumps(redact(value), default=lambda item: redact_text(str(item)), **kwargs)
