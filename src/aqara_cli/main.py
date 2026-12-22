"""Aqara Open Cloud CLI — Click command group and all subcommands."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import click
from click.exceptions import NoArgsIsHelpError

from . import api, config, redaction


_REFRESH_REAUTHORIZATION = (
    "No refresh token is saved in credentials.json. Save the pair with "
    "`aqara auth get-token` without `--no-save`, or sign in again with "
    "`aqara auth browser-flow`."
)


class _ValidationError(click.BadParameter):
    """An application validation error whose message contains no user input."""


class _UsageError(click.UsageError):
    """An application usage error whose message contains no user input."""


def _safe_usage_error(error: click.UsageError) -> click.UsageError:
    # Build parser diagnostics from the command definition. Click can include
    # raw or repr-quoted argv values in both the message and the exception.
    if isinstance(error, (_UsageError, _ValidationError, NoArgsIsHelpError)):
        return error
    if isinstance(error, getattr(click.exceptions, "NoSuchCommand", ())):
        message = "No such command."
        suggestions = sorted(error.possibilities or ())
        if len(suggestions) == 1:
            message += f" Did you mean {suggestions[0]!r}?"
        elif suggestions:
            names = ", ".join(repr(name) for name in suggestions)
            message += f" (Did you mean one of: {names}?)"
        return click.UsageError(message, error.ctx)
    if type(error) is click.UsageError and error.message.startswith("No such command "):
        # Click versions before 8.4 report unknown commands as plain usage errors.
        return click.UsageError("No such command.", error.ctx)
    if isinstance(error, click.MissingParameter):
        return click.MissingParameter(ctx=error.ctx, param=error.param, param_type=error.param_type)
    if isinstance(error, click.BadParameter):
        message = "Check the expected value in --help."
        if error.param is not None and isinstance(error.param.type, click.Choice):
            message = error.param.type.get_invalid_choice_message(redaction.MASK, error.ctx)
        return click.BadParameter(message, ctx=error.ctx, param=error.param)
    if isinstance(error, click.NoSuchOption):
        # Let Click format suggestions from its registered options using a fixed message.
        message = click.NoSuchOption(
            error.option_name, message="Unknown option.", possibilities=error.possibilities,
        ).format_message()
        return click.UsageError(message, error.ctx)
    if isinstance(error, click.BadOptionUsage):
        # Parser arity errors may have no context. Keep only Click's templates
        # that contain a registered option name and no supplied value.
        name = error.option_name
        if re.fullmatch(r"-{1,2}[a-zA-Z][a-zA-Z0-9-]*", name) and re.fullmatch(
            rf"Option {re.escape(repr(name))} "
            r"(?:does not take a value|requires an argument|requires [0-9]+ arguments)\.",
            error.message,
        ):
            return click.UsageError(error.message, error.ctx)
        return click.UsageError("Invalid option usage. See --help for expected values.", error.ctx)
    return click.UsageError("Unexpected command or arguments. See --help for usage.", error.ctx)


class SafeGroup(click.Group):
    def main(self, args=None, *positional, **kwargs):
        # Click formats usage errors outside invoke(), so keep the redaction
        # scope active for parsing, execution, and error reporting.
        args = list(sys.argv[1:] if args is None else args)
        with redaction.scope():
            api._load_env()
            for index, arg in enumerate(args):
                if arg.startswith("--app-key="):
                    redaction.remember(arg.partition("=")[2], private=True)
                if arg == "--app-key" and index + 1 < len(args):
                    redaction.remember(args[index + 1], private=True)
            try:
                result = super().main(args, *positional, **{**kwargs, "standalone_mode": False})
                if kwargs.get("standalone_mode", True):
                    raise SystemExit(result if isinstance(result, int) else 0)
                return result
            except click.UsageError as exc:
                error = _safe_usage_error(exc)
                if not kwargs.get("standalone_mode", True):
                    raise error from None
                error.show()
                raise SystemExit(error.exit_code) from None
            except click.ClickException as exc:
                message = redaction.redact_text(exc.format_message())
                exc.format_message = lambda: message
                if not kwargs.get("standalone_mode", True):
                    raise
                exc.show()
                raise SystemExit(exc.exit_code) from None
            except (KeyboardInterrupt, click.Abort):
                if not kwargs.get("standalone_mode", True):
                    raise
                click.echo("Aborted!", err=True)
                raise SystemExit(1) from None
            except Exception as exc:
                message = str(exc) if isinstance(exc, api.AqaraError) else "Command failed"
                error = click.ClickException(redaction.redact_text(message))
                if not kwargs.get("standalone_mode", True):
                    raise error from None
                error.show()
                raise SystemExit(error.exit_code) from None


def _json(data, **kwargs) -> None:
    """Print redacted JSON to stdout."""
    click.echo(redaction.dumps(data, **kwargs))


def _token_output(data, access_token, refresh_token, *, no_save):
    if no_save:
        click.echo(
            "Warning: stdout contains credentials. Keep it out of logs and shared output.",
            err=True,
        )
        safe = redaction.redact(data)
        safe.update(
            access_token=redaction.redact_text(access_token, allow_tokens=True),
            refresh_token=(
                redaction.redact_text(refresh_token, allow_tokens=True) if refresh_token else None
            ),
        )
        click.echo(json.dumps(safe, indent=2))
    else:
        _json({
            **data,
            "access_token_saved": True,
            "refresh_token_saved": bool(refresh_token),
        })


def _resolve_home(home: str | None) -> str | None:
    """Resolve the home position id from --home, config, or None.

    Accepts a literal position id (``real1.xxx``) or a home name; in the
    latter case, queries the API to look it up.
    """
    if not home:
        return config.get_default_home()
    if home.startswith("real1.") or home.startswith("real2."):
        return home
    # Look up by name
    for h in api.query_homes():
        if h.get("positionName") == home:
            return h.get("positionId")
    raise click.ClickException(
        f"home {home!r} not found. Run `aqara homes` to see available homes."
    )


@click.group(cls=SafeGroup)
@click.option(
    "--home",
    "home",
    default=None,
    help="Home name or position id. Overrides config; falls back to no filter.",
)
@click.pass_context
def cli(ctx, home):
    """Aqara Open Cloud CLI."""
    ctx.ensure_object(dict)
    ctx.obj["home"] = home


# ---------------------------------------------------------------------------
# info — auth state + default home
# ---------------------------------------------------------------------------
@cli.command()
@click.pass_context
def info(ctx):
    """Show auth status, default home, and version info."""
    env = api._load_env()
    have = {k: bool(env.get(k)) for k in api.ENV_KEYS}
    region = env.get("AQARA_OPEN_REGION", "usa")
    default_home = config.get_default_home()
    out = {
        "region": region,
        "endpoint": api._endpoint(region) if have.get("AQARA_OPEN_APP_ID") else None,
        "credentials_present": have,
        "default_home": default_home,
    }
    if all(have[k] for k in ("AQARA_OPEN_APP_ID", "AQARA_OPEN_APP_KEY", "AQARA_OPEN_KEY_ID")):
        # Light auth check
        try:
            homes = api.query_homes()
            out["auth_ok"] = True
            out["homes"] = [{"id": h.get("positionId"), "name": h.get("positionName")} for h in homes]
        except api.AqaraError as exc:
            out["auth_ok"] = False
            out["error"] = str(exc)
    _json(out)


# ---------------------------------------------------------------------------
# homes — list top-level positions
# ---------------------------------------------------------------------------
@cli.command()
def homes():
    """List the homes the credentials can see."""
    _json(api.query_homes())


# ---------------------------------------------------------------------------
# home — group: set/get default home
# ---------------------------------------------------------------------------
@cli.group()
def home():
    """Manage the default home (persisted in ~/.config/aqara-cli/config.json)."""


@home.command("set")
@click.argument("name_or_id")
def home_set(name_or_id):
    """Set the default home by name or position id.

    The default home scopes subsequent ``devices`` / ``rooms`` / ``scenes``
    commands. Use ``aqara homes`` to find names.
    """
    pid = _resolve_home(name_or_id)
    if pid is None:
        raise click.ClickException(f"could not resolve home {name_or_id!r}")
    config.set_default_home(pid)
    _json({"default_home": pid, "set": True})


@home.command("clear")
def home_clear():
    """Clear the default home (subsequent commands will show data across all homes)."""
    config.set_default_home(None)
    _json({"default_home": None, "cleared": True})


# ---------------------------------------------------------------------------
# rooms — list positions under the current home
# ---------------------------------------------------------------------------
@cli.command()
@click.pass_context
def rooms(ctx):
    """List rooms in the default (or --home) home."""
    home_id = _resolve_home(ctx.obj.get("home"))
    if not home_id:
        raise click.ClickException(
            "no home selected — pass --home <name> or run `aqara home set <name>`"
        )
    _json(api.query_rooms(home_id))


# ---------------------------------------------------------------------------
# devices — list devices (optionally filtered to current home)
# ---------------------------------------------------------------------------
@cli.command()
@click.option(
    "--all-homes",
    is_flag=True,
    help="Include devices from every home the credentials can see.",
)
@click.pass_context
def devices(ctx, all_homes):
    """List devices.

    By default, filters to the current home (--home, or `aqara home set`).
    Pass --all-homes to see everything.
    """
    all_devs = api.query_devices()
    if all_homes:
        _json(all_devs)
        return

    home_id = _resolve_home(ctx.obj.get("home"))
    if not home_id:
        # No default home — fall back to showing all with a hint.
        click.echo(
            "(no default home set — showing all devices. "
            "Run `aqara home set <name>` to scope by home.)",
            err=True,
        )
        _json(all_devs)
        return

    room_ids = {r["positionId"] for r in api.query_rooms(home_id)}
    scoped = [d for d in all_devs if d.get("positionId") in room_ids]
    _json(scoped)


@cli.command("device-status")
@click.argument("did")
def device_status(did):
    """Query the current state of a device by ``did``."""
    _json(api.query_device_status(did))


# ---------------------------------------------------------------------------
# rename — device
# ---------------------------------------------------------------------------
@cli.command()
@click.argument("did")
@click.argument("new_name")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would change without writing.",
)
def rename(did, new_name, dry_run):
    """Rename a device (intent: config.device.name).

    Example:
        aqara rename lumi.example1234abcd "Front Door Sensor"
    """
    if not new_name or not new_name.strip():
        raise _ValidationError(
            "new_name must not be empty.", param_hint="'NEW_NAME'"
        )
    if dry_run:
        _json({
            "did": did,
            "new_name": new_name,
            "dry_run": True,
            "would_send": {"intent": "config.device.name", "data": {"did": did, "name": new_name}},
        })
        return
    resp = api.rename_device(did, new_name)
    _json({"did": did, "new_name": new_name, "response": resp})


# ---------------------------------------------------------------------------
# move — device → different position
# ---------------------------------------------------------------------------
@cli.command()
@click.argument("did")
@click.argument("position_id")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would change without writing.",
)
def move(did, position_id, dry_run):
    """Move a device to a different position/room.

    Example:
        aqara move lumi.example1234abcd real2.exampleRoomId
    """
    if dry_run:
        _json({
            "did": did,
            "position_id": position_id,
            "dry_run": True,
            "would_send": {
                "intent": "config.device.position",
                "data": {"dids": [did], "positionId": position_id},
            },
        })
        return
    resp = api.move_device(did, position_id)
    _json({"did": did, "position_id": position_id, "response": resp})


# ---------------------------------------------------------------------------
# room — group: rename / create / delete positions
# ---------------------------------------------------------------------------
@cli.group()
def room():
    """Manage rooms (positions) in the current home.

    `room rename`, `room create`, `room delete` use the
    `config.position.update` / `.create` / `.delete` intents.
    """


@room.command("rename")
@click.argument("position_id")
@click.argument("new_name")
@click.option("--dry-run", is_flag=True)
def room_rename(position_id, new_name, dry_run):
    """Rename a room.

    Use `config.position.update`; the seemingly-named `config.position.name`
    returns 403 in practice.

    Example:
        aqara room rename real2.exampleLivingRoom "Living Room"
    """
    if not new_name or not new_name.strip():
        raise _ValidationError(
            "new_name must not be empty.", param_hint="'NEW_NAME'"
        )
    if dry_run:
        _json({
            "position_id": position_id,
            "new_name": new_name,
            "dry_run": True,
            "would_send": {
                "intent": "config.position.update",
                "data": {"positionId": position_id, "positionName": new_name},
            },
        })
        return
    resp = api.rename_position(position_id, new_name)
    _json({"position_id": position_id, "new_name": new_name, "response": resp})


@room.command("create")
@click.argument("name")
@click.option(
    "--home",
    "home_id",
    default=None,
    help="Home position id (defaults to current --home / `home set`).",
)
@click.option("--dry-run", is_flag=True)
@click.pass_context
def room_create(ctx, name, home_id, dry_run):
    """Create a new room under the given (or default) home.

    Example:
        aqara room create "Mudroom"
    """
    if not name or not name.strip():
        raise _ValidationError("name must not be empty.", param_hint="'NAME'")

    parent = home_id or _resolve_home(ctx.obj.get("home"))
    if not parent:
        raise click.ClickException(
            "no home id — pass --home <id> or run `aqara home set <name>`"
        )

    if dry_run:
        _json({
            "name": name,
            "parent_position_id": parent,
            "dry_run": True,
            "would_send": {
                "intent": "config.position.create",
                "data": {"positionName": name, "parentPositionId": parent},
            },
        })
        return
    resp = api.create_position(name, parent)
    _json({
        "name": name,
        "parent_position_id": parent,
        "created_position_id": (resp.get("result") or {}).get("positionId"),
        "response": resp,
    })


@room.command("delete")
@click.argument("position_id")
@click.option("--dry-run", is_flag=True)
def room_delete(position_id, dry_run):
    """Delete a room. The API refuses if devices are still associated;
    move them out (via `aqara move`) first.

    Note: this intent takes singular `positionId`. The seemingly-natural
    `positionIds: [list]` form returns 302.
    """
    if dry_run:
        _json({
            "position_id": position_id,
            "dry_run": True,
            "would_send": {
                "intent": "config.position.delete",
                "data": {"positionId": position_id},
            },
        })
        return
    resp = api.delete_position(position_id)
    _json({"position_id": position_id, "response": resp})


# ---------------------------------------------------------------------------
# scenes
# ---------------------------------------------------------------------------
@cli.command()
def scenes():
    """List scenes the credentials can see."""
    _json(api.query_scenes())


@cli.command("scene-run")
@click.argument("scene_id")
def scene_run(scene_id):
    """Run a scene by id."""
    _json(api.run_scene(scene_id))


# ---------------------------------------------------------------------------
# call — raw escape hatch
# ---------------------------------------------------------------------------
@cli.command()
@click.argument("intent")
@click.option(
    "--data",
    "data_json",
    default="{}",
    help="JSON body for the intent (defaults to empty object).",
)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Print the outbound request with credentials redacted.",
)
def call(intent, data_json, verbose):
    """Make a raw Aqara Open API call by intent.

    Examples:
        aqara call query.position.info --data '{"pageNum":1,"pageSize":50}'
    """
    if intent.strip().casefold() == "config.auth.refreshtoken":
        raise click.ClickException("Use `aqara refresh` to rotate and save your tokens.")
    try:
        data = json.loads(data_json)
    except json.JSONDecodeError as exc:
        raise _ValidationError(
            f"--data must be valid JSON (line {exc.lineno}, column {exc.colno})."
        ) from None
    _json(api.call(intent, data, verbose=verbose))


# ---------------------------------------------------------------------------
# auth — bootstrap + recurring-refresher install
# ---------------------------------------------------------------------------
@cli.group()
def auth():
    """One-time bootstrap and recurring-refresher management.

    First-time setup is a two-step OAuth flow:

      1. `aqara auth request-code <your-email>` — Aqara emails a code.
      2. `aqara auth get-token <your-email> <code>` — exchange for tokens.

    After that, install the launchd refresher so the tokens never expire:

      3. `aqara auth install-refresher`
    """


@auth.command("set-app")
@click.option("--app-id", required=True, help="AppId from developer.aqara.com")
@click.option("--app-key", help="AppKey from developer.aqara.com (visible in process arguments).")
@click.option("--app-key-stdin", is_flag=True, help="Read the AppKey from standard input.")
@click.option("--key-id", required=True, help="KeyId from developer.aqara.com")
@click.option(
    "--region",
    type=click.Choice(["usa", "cn", "eu", "ru", "kr"]),
    default="usa",
    show_default=True,
)
def auth_set_app(app_id, app_key, app_key_stdin, key_id, region):
    """Persist your developer-app credentials to ~/.config/aqara-cli/credentials.json.

    Alternative to setting AQARA_OPEN_APP_ID/_KEY/_ID/_REGION as env vars.
    """
    if app_key is not None:
        if app_key_stdin:
            raise _UsageError("Choose either --app-key or --app-key-stdin.")
        click.echo("Warning: --app-key exposes the key in process arguments. Use --app-key-stdin.", err=True)
    elif app_key_stdin:
        app_key = sys.stdin.readline().rstrip("\r\n")
    else:
        app_key = os.environ.get("AQARA_OPEN_APP_KEY") or os.environ.get("aqara_open_app_key")
    if not app_key:
        raise _UsageError("Provide an app key using --app-key-stdin or AQARA_OPEN_APP_KEY.")
    redaction.remember(app_key, private=True)
    from . import config as _config

    _config.update_credentials(
        app_id=app_id, app_key=app_key, key_id=key_id, region=region,
    )
    _json({
        "saved_to": str(_config.CREDENTIALS_FILE),
        "fields": ["app_id", "app_key", "key_id", "region"],
    })


@auth.command("request-code")
@click.argument("account")
@click.option(
    "--account-type",
    type=int,
    default=0,
    show_default=True,
    help="0 = email, 1 = phone (China), 2 = phone (international).",
)
@click.option(
    "--validity",
    default="30d",
    show_default=True,
    help="Requested access-token lifetime (e.g. 1h, 7d, 30d). Maximum is "
         "controlled by your app's settings at developer.aqara.com.",
)
def auth_request_code(account, account_type, validity):
    """Step 1 of the OAuth bootstrap. Aqara emails/SMSes a verification code
    to ``account``.

    Example:
        aqara auth request-code you@example.com
    """
    resp = api.request_auth_code(account, account_type=account_type, validity=validity)
    _json({
        "account": account,
        "sent": True,
        "next": "Run `aqara auth get-token {account} <code>` with the code "
                "you receive.".format(account=account),
        "response": resp,
    })


@auth.command("get-token")
@click.argument("account")
@click.argument("auth_code")
@click.option(
    "--account-type",
    type=int,
    default=0,
    show_default=True,
)
@click.option(
    "--no-save",
    is_flag=True,
    help="Don't write tokens to credentials.json — just print them so you "
         "can export them yourself.",
)
def auth_get_token(account, auth_code, account_type, no_save):
    """Step 2 of the OAuth bootstrap. Exchange the verification code for
    AccessToken + RefreshToken and persist them to credentials.json.

    Example:
        aqara auth get-token you@example.com 123456
    """
    redaction.remember(auth_code, private=True)
    resp = api.exchange_auth_code(account, auth_code, account_type=account_type)
    _finish_token_exchange(resp.get("result"), no_save=no_save, account=account)


def _finish_token_exchange(result, *, no_save, **metadata):
    if not isinstance(result, dict):
        raise click.ClickException("Aqara returned an unexpected token response.")
    redaction.observe(result)
    access_token = result.get("accessToken") or result.get("access_token")
    refresh_token = result.get("refreshToken") or result.get("refresh_token")
    if not isinstance(access_token, str) or not access_token:
        raise click.ClickException("Aqara token response omitted the access token.")
    if not isinstance(refresh_token, str):
        refresh_token = None
    expires_in = result.get("expiresIn") or result.get("expires_in")
    open_id = result.get("openId") or result.get("open_id") or result.get("openid")
    if no_save:
        next_step = (
            "Export AQARA_OPEN_ACCESS_TOKEN and AQARA_OPEN_REFRESH_TOKEN if needed. "
            "A complete token pair in credentials.json takes precedence over exported tokens."
        )
    else:
        # If Aqara returns only a new access token, the stored refresh token stays valid.
        config.update_credentials(
            access_token=access_token,
            refresh_token=refresh_token,
            open_id=open_id,
        )
        effective = api._load_env()
        saved_refresh_token = config.load_credentials().get("refresh_token")
        access_token_active = effective.get("AQARA_OPEN_ACCESS_TOKEN") == access_token
        metadata["access_token_active"] = access_token_active
        if not access_token_active:
            next_step = (
                "The exported access token still takes precedence because credentials.json "
                "has no complete token pair. Run "
                "`unset AQARA_OPEN_ACCESS_TOKEN aqara_open_access_token` to use the saved access token."
            )
            if not saved_refresh_token:
                next_step += " " + _REFRESH_REAUTHORIZATION
        elif saved_refresh_token:
            next_step = "Run `aqara auth install-refresher` to keep tokens fresh automatically."
        else:
            next_step = _REFRESH_REAUTHORIZATION
    _token_output({
        **metadata,
        "expires_in": expires_in,
        "open_id": open_id,
        "saved_to_credentials_file": not no_save,
        "next": next_step,
    }, access_token, refresh_token, no_save=no_save)


@auth.command("browser-flow")
@click.option(
    "--port",
    type=int,
    default=8765,
    show_default=True,
    help="Local port for the OAuth callback listener.",
)
@click.option(
    "--no-save",
    is_flag=True,
    help="Don't write tokens to credentials.json — just print them.",
)
@click.option(
    "--no-browser",
    is_flag=True,
    help="Don't auto-open the browser — print the URL and wait for you to "
         "visit it manually (useful over SSH).",
)
def auth_browser_flow(port, no_save, no_browser):
    """Bootstrap tokens via Aqara's OAuth web flow.

    **This is the path most users need** — Aqara's email-code flow
    (`request-code` / `get-token`) is unreliable. The browser flow is
    documented at developer.aqara.com under "Interface Authorization" and
    works consistently.

    Walks you through:

      1. Starts a local HTTPS callback listener on http://localhost:<port>/callback.
      2. Opens https://open-<region>.aqara.com/v3.0/open/authorize in your browser.
      3. You sign in (if needed) and click Authorize.
      4. Aqara redirects back to the local listener with `?code=...`.
      5. The code is exchanged for AccessToken + RefreshToken via the
         /v3.0/open/access_token endpoint.
      6. Tokens are written to credentials.json (or printed with --no-save).

    **Prerequisite:** in your developer.aqara.com app settings, add
    `http://localhost:<port>/callback` as an authorized Redirect URI. Without
    that, Aqara rejects the authorize request with an unhelpful generic error.
    """
    import http.server
    import secrets as _secrets
    import urllib.parse
    import webbrowser
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    env = api._load_env()
    app_id = env.get("AQARA_OPEN_APP_ID")
    app_key = env.get("AQARA_OPEN_APP_KEY")
    region = env.get("AQARA_OPEN_REGION", "usa")
    if not app_id or not app_key:
        raise click.ClickException(
            "missing AQARA_OPEN_APP_ID / AQARA_OPEN_APP_KEY — run "
            "`aqara auth set-app ...` first."
        )
    domain = api.REGION_DOMAINS.get(region.lower())
    if not domain:
        raise click.ClickException(f"unknown region {region!r}")

    redirect_uri = f"http://localhost:{port}/callback"

    captured: dict[str, str] = {}

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            url = urllib.parse.urlparse(self.path)
            if url.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            params = urllib.parse.parse_qs(url.query)
            captured["code"] = (params.get("code") or [""])[0]
            captured["state"] = (params.get("state") or [""])[0]
            captured["error"] = (params.get("error") or [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = (
                "Authorization received. You can close this tab."
                if captured.get("code") else
                "Authorization failed."
            )
            self.wfile.write(f"<html><body><h2>{msg}</h2></body></html>".encode())

        def log_message(self, fmt, *args):  # silence
            return

    try:
        srv = http.server.HTTPServer(("127.0.0.1", port), CallbackHandler)
    except OSError:
        raise click.ClickException(
            f"can't bind to port {port}. Pass --port <other> or stop whatever's using it."
        ) from None

    state = _secrets.token_hex(8)
    auth_url = (
        f"https://{domain}/v3.0/open/authorize?"
        + urllib.parse.urlencode({
            "client_id": app_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": state,
        })
    )

    click.echo(redaction.redact_text(f"Authorize URL:\n  {auth_url}\n"), err=True)
    click.echo(
        f"After you click Authorize, your browser will redirect to {redirect_uri}\n"
        "which this command is listening on. Waiting...\n",
        err=True,
    )
    click.echo(
        "IMPORTANT: make sure your dev app at developer.aqara.com has\n"
        f"  {redirect_uri}\n"
        "registered as an authorized Redirect URI. Without that the\n"
        "authorize page will show a generic error.\n",
        err=True,
    )

    if not no_browser:
        webbrowser.open(auth_url)

    srv.handle_request()
    srv.server_close()

    if captured.get("state") != state:
        raise click.ClickException("OAuth callback state mismatch.")
    if captured.get("error"):
        raise click.ClickException("Aqara rejected authorization.")
    code = captured.get("code")
    if not code:
        raise click.ClickException("no code captured from the callback")

    redaction.remember(code, private=True)
    click.echo("Exchanging the authorization code for tokens...", err=True)

    token_url = f"https://{domain}/v3.0/open/access_token"
    form = urllib.parse.urlencode({
        "client_id": app_id,
        "client_secret": app_key,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code": code,
    }).encode("utf-8")
    req = Request(
        token_url,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except HTTPError as exc:
        raise api.AqaraHTTPError(exc.code) from None
    except OSError:
        raise click.ClickException("Aqara token exchange request failed.") from None
    except ValueError:
        raise click.ClickException("Aqara returned an invalid JSON token response.") from None

    if not isinstance(data, dict):
        raise click.ClickException("Aqara returned an unexpected token response.")
    redaction.observe(data)
    code = data.get("code")
    if code is not None and (type(code) is not int or code != 0):
        raise api.AqaraError(
            f"Aqara rejected the token exchange (code={code})."
            if type(code) is int else "Aqara rejected the token exchange.",
            code=code,
        )
    if data.get("error"):
        raise click.ClickException("Aqara rejected the token exchange.")
    result = data.get("result")
    _finish_token_exchange(data if result is None else result, no_save=no_save)


def _refresh_log_path():
    return Path.home() / "Library" / "Logs" / "aqara-cli" / "refresh.log"


@contextmanager
def _open_refresh_log(path, *, create=False, scrub=False):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
        path.parent.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.parent.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(path.name, flags, 0o600, dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("refresh log must be a regular file")
        os.fchmod(fd, 0o600)
        if scrub:
            _scrub_refresh_log(fd)
        yield fd
    finally:
        os.close(fd)


@auth.command("install-refresher")
@click.option(
    "--interval-days",
    type=float,
    default=5.0,
    show_default=True,
    help="How often to refresh. Aqara tokens are 7d (access) / 30d (refresh) "
         "by default; 5 days keeps both well inside their windows.",
)
@click.option(
    "--label",
    default="com.shahine.aqara-cli.refresh",
    show_default=True,
    help="launchd job label.",
)
def auth_install_refresher(interval_days, label):
    """Install a macOS launchd agent that runs ``aqara refresh`` periodically.

    Writes ``~/Library/LaunchAgents/<label>.plist`` and loads it. The agent
    runs as your user and uses the same credentials.json the CLI does, so
    refreshed tokens persist there for the next shell.

    Logs land at ``~/Library/Logs/aqara-cli/refresh.log``.

    Only supported on macOS.
    """
    import shutil
    import subprocess
    import sys as _sys

    if _sys.platform != "darwin":
        raise click.ClickException(
            "install-refresher is macOS-only (uses launchd). On Linux, set up "
            "a systemd timer; on other systems, use cron. Both should call "
            "`aqara refresh`."
        )

    if not config.load_credentials().get("refresh_token"):
        raise click.ClickException(_REFRESH_REAUTHORIZATION)

    aqara_path = shutil.which("aqara")
    if not aqara_path:
        raise click.ClickException(
            "could not locate the `aqara` executable on PATH — install with "
            "`pipx install aqara-cli` first."
        )

    log_file = _refresh_log_path()
    try:
        with _open_refresh_log(log_file, create=True, scrub=True):
            pass
    except OSError:
        raise click.ClickException("Could not secure the refresh log.") from None

    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist_dir.mkdir(parents=True, exist_ok=True)
    plist_path = plist_dir / f"{label}.plist"

    interval_seconds = int(interval_days * 86400)
    plist_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>

    <key>ProgramArguments</key>
    <array>
        <string>{aqara_path}</string>
        <string>refresh</string>
        <string>--scheduled</string>
    </array>

    <!-- Refresh every {interval_days} day(s). Default Aqara token lifetimes
         are 7d (access) / 30d (refresh, rotated on each refresh), so 5d
         keeps both well inside their windows. -->
    <key>StartInterval</key>
    <integer>{interval_seconds}</integer>

    <key>RunAtLoad</key>
    <false/>

    <key>ProcessType</key>
    <string>Background</string>

    <key>Umask</key>
    <integer>63</integer>

</dict>
</plist>
"""
    plist_path.write_text(plist_xml)

    # Unload first in case it's already loaded under the same label.
    subprocess.run(
        ["launchctl", "unload", str(plist_path)],
        check=False, capture_output=True,
    )
    result = subprocess.run(
        ["launchctl", "load", str(plist_path)],
        check=False, capture_output=True, text=True,
    )
    loaded = result.returncode == 0
    _json({
        "installed": loaded,
        "plist_path": str(plist_path),
        "label": label,
        "interval_seconds": interval_seconds,
        "interval_days": interval_days,
        "log_file": str(log_file),
        "launchctl_output": (result.stdout + result.stderr).strip() or None,
    })


@auth.command("uninstall-refresher")
@click.option(
    "--label",
    default="com.shahine.aqara-cli.refresh",
    show_default=True,
)
def auth_uninstall_refresher(label):
    """Unload and remove the launchd refresher installed via install-refresher."""
    import subprocess

    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    if not plist_path.exists():
        _json({"removed": False, "reason": "plist not found", "path": str(plist_path)})
        return
    subprocess.run(
        ["launchctl", "unload", str(plist_path)],
        check=False, capture_output=True,
    )
    plist_path.unlink()
    _json({"removed": True, "path": str(plist_path), "label": label})


@auth.command("status")
def auth_status():
    """Show whether the launchd refresher is loaded + the last log lines."""
    import subprocess

    label = "com.shahine.aqara-cli.refresh"
    log_file = _refresh_log_path()
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"

    listed = subprocess.run(
        ["launchctl", "list", label],
        check=False, capture_output=True, text=True,
    )
    last_log = ""
    try:
        with _open_refresh_log(log_file) as fd:
            if fd is not None:
                with os.fdopen(fd, "rb", closefd=False) as log:
                    last_log = "\n".join(_safe_refresh_tail(log))
    except OSError:
        pass

    _json({
        "label": label,
        "plist_exists": plist_path.exists(),
        "plist_path": str(plist_path),
        "log_file": str(log_file),
        "loaded": listed.returncode == 0,
        "launchctl_output": listed.stdout.strip() or None,
        "log_tail": last_log,
    })


# ---------------------------------------------------------------------------
# refresh — manually refresh the access token
# ---------------------------------------------------------------------------
_REFRESH_MESSAGES = {
    "no refresh token configured",
    "missing Aqara developer app credentials",
    "unknown Aqara region",
    api.AqaraHTTPError.summary,
    "could not reach Aqara",
    "Aqara returned an invalid JSON response",
    "Aqara returned an unexpected response",
    "Aqara rejected the refresh request",
    "Aqara refresh response omitted the access token",
    "could not save refreshed tokens",
    "refresh failed",
}


def _parse_refresh_summary(line):
    """Accept only the keys and values emitted by the safe refresh command."""
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    timestamp = record.get("timestamp")
    if not isinstance(timestamp, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", timestamp
    ):
        return None
    if record.get("refreshed") is True:
        if set(record) == {"timestamp", "refreshed", "expires_in"}:
            if type(record["expires_in"]) in (int, type(None)):
                return record
    if record.get("refreshed") is False:
        if set(record) == {"timestamp", "refreshed", "error_code", "error_message"}:
            message = record["error_message"]
            if type(record["error_code"]) in (int, type(None)):
                if isinstance(message, str) and message in _REFRESH_MESSAGES:
                    return record
    return None


def _scrub_refresh_log(fd):
    """Remove legacy data in place while holding the log lock."""
    import fcntl

    with os.fdopen(fd, "r+b", closefd=False) as log:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            lines = log.readlines()
            summaries = [
                (json.dumps(record) + "\n").encode()
                for line in lines
                if (record := _parse_refresh_summary(line)) is not None
            ]
            if summaries != lines:
                log.seek(0)
                log.writelines(summaries)
                log.truncate()
                log.flush()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def _safe_refresh_tail(lines):
    from collections import deque

    return deque(
        (redaction.dumps(record) for line in lines
         if (record := _parse_refresh_summary(line)) is not None),
        maxlen=20,
    )


def _refresh_record(verbose):
    record = {"timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        resp = api.refresh_access_token(verbose=verbose)
    except Exception as exc:
        if isinstance(exc, api.AqaraHTTPError):
            message = exc.summary
        else:
            message = str(exc) if isinstance(exc, api.AqaraError) else "refresh failed"
        return {
            **record,
            "refreshed": False,
            "error_code": exc.code if isinstance(exc, api.AqaraError) else None,
            "error_message": message if message in _REFRESH_MESSAGES else "refresh failed",
        }
    expires_in = resp["result"].get("expiresIn")
    return {
        **record,
        "refreshed": True,
        "expires_in": expires_in if type(expires_in) is int else None,
    }


@cli.command()
@click.option("-v", "--verbose", is_flag=True)
@click.option("--scheduled", is_flag=True, hidden=True)
def refresh(verbose, scheduled):
    """Refresh and save the tokens. Print a timestamped status summary."""
    if scheduled:
        import fcntl

        try:
            with _open_refresh_log(_refresh_log_path(), create=True, scrub=True) as fd:
                record = _refresh_record(verbose)
                with os.fdopen(fd, "ab", closefd=False) as log:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    try:
                        log.seek(0, os.SEEK_END)
                        log.write((redaction.dumps(record) + "\n").encode())
                        log.flush()
                    finally:
                        fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            raise click.ClickException("Could not write to the private refresh log.") from None
    else:
        if sys.platform == "darwin":
            try:
                with _open_refresh_log(_refresh_log_path(), scrub=True):
                    pass
            except OSError:
                click.echo("Warning: Could not secure the refresh log.", err=True)
        record = _refresh_record(verbose)
        _json(record)
    if not record["refreshed"]:
        raise click.exceptions.Exit(1)


if __name__ == "__main__":
    cli()
