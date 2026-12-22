import json
import os
import plistlib
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from io import BytesIO
from pathlib import Path
from threading import Event
from urllib.error import URLError

import pytest
from click import Group
from click.testing import CliRunner

from aqara_cli import api, config, redaction
from aqara_cli.main import _refresh_log_path, cli

APP_KEY = "test-app-secret"
OLD_ACCESS = "test-old-access"
OLD_REFRESH = "test-old-refresh"
NEW_ACCESS = "test-new-access"
NEW_REFRESH = "test-new-refresh"
SIGNATURE = "test-signature"
PAIR = {"accessToken": NEW_ACCESS, "refreshToken": NEW_REFRESH, "expiresIn": 3600}
SECRETS = (APP_KEY, OLD_ACCESS, OLD_REFRESH, NEW_ACCESS, NEW_REFRESH, SIGNATURE)


@pytest.fixture
def fake_app(monkeypatch):
    monkeypatch.setenv("AQARA_OPEN_APP_ID", "example-app")
    monkeypatch.setenv("AQARA_OPEN_KEY_ID", "example-key-id")
    monkeypatch.setenv("AQARA_OPEN_APP_KEY", APP_KEY)
    monkeypatch.setenv("AQARA_OPEN_ACCESS_TOKEN", OLD_ACCESS)
    monkeypatch.setenv("AQARA_OPEN_REFRESH_TOKEN", OLD_REFRESH)
    monkeypatch.setattr(api, "_sign", lambda *args: SIGNATURE)


def respond(monkeypatch, payload):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    monkeypatch.setattr(api, "urlopen", lambda *args, **kwargs: BytesIO(raw))


def assert_clean(output):
    for secret in SECRETS:
        assert secret not in output


@pytest.mark.parametrize("no_save", [False, True])
def test_get_token(monkeypatch, fake_app, no_save):
    respond(monkeypatch, {
        "code": 0, "result": {**PAIR, "openId": f"echo {NEW_ACCESS} {APP_KEY}"},
    })
    args = ["auth", "get-token", "example-account", "example-code"]
    result = CliRunner().invoke(cli, args + (["--no-save"] if no_save else []))
    assert result.exit_code == 0, result.output
    assert_clean(result.stderr)
    payload = json.loads(result.stdout)
    if no_save:
        assert "Warning" in result.stderr
        assert "credentials.json takes precedence" in payload["next"]
        assert payload.pop("access_token") == NEW_ACCESS
        assert payload.pop("refresh_token") == NEW_REFRESH
        assert not config.CREDENTIALS_FILE.exists()
    else:
        assert payload["access_token_saved"] is True
        assert payload["refresh_token_saved"] is True
        assert config.load_credentials()["access_token"] == NEW_ACCESS
    assert_clean(json.dumps(payload))


@pytest.mark.parametrize("payload", [
    {"code": 0, "result": {"refreshToken": NEW_REFRESH}},
    {"code": 105, "message": f"echo {NEW_ACCESS} {APP_KEY}", "result": PAIR},
    f"invalid response {NEW_ACCESS} {NEW_REFRESH}".encode(),
])
def test_get_token_error(monkeypatch, fake_app, payload):
    respond(monkeypatch, payload)
    result = CliRunner().invoke(cli, ["auth", "get-token", "example-account", "code", "--no-save"])
    assert result.exit_code == 1
    assert "Error:" in result.stderr
    assert_clean(result.output)
    assert not config.CREDENTIALS_FILE.exists()


@pytest.mark.parametrize("code", [0, 42])
def test_raw_call_redacts_nested_credentials_and_verbose_request(monkeypatch, fake_app, code):
    respond(monkeypatch, {
        "code": code,
        "message": f"echo {NEW_ACCESS} {NEW_REFRESH} {APP_KEY} {SIGNATURE}",
        "result": [{"ACCESS_TOKEN": NEW_ACCESS, "refresh-token": NEW_REFRESH,
                    "client_secret": APP_KEY, "Signature": SIGNATURE}],
    })
    result = CliRunner().invoke(cli, [
        "call", "example.intent", "-v", "--data", json.dumps({
            "refreshToken": OLD_REFRESH, "appKey": APP_KEY, "extra": f"echo {OLD_ACCESS}",
        }),
    ])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["result"][0]["ACCESS_TOKEN"] == "[redacted]"
    assert "POST " in result.stderr
    assert_clean(result.output)


def test_api_error_redacts_tokens_in_message_and_nested_details(monkeypatch, fake_app):
    respond(monkeypatch, {
        "code": 42, "msgDetails": {"reason": f"denied {NEW_ACCESS} {SIGNATURE} {APP_KEY}"},
        "result": PAIR,
    })
    result = CliRunner().invoke(cli, ["scenes"])
    assert result.exit_code == 1
    assert "denied" in result.stderr
    assert_clean(result.output)


def test_direct_call_redacts_diagnostics_and_preserves_payload(monkeypatch, fake_app, capsys):
    echo = " ".join(SECRETS)
    payload = {"code": 42, "message": echo, "result": {**PAIR, "sign": SIGNATURE}}
    respond(monkeypatch, payload)

    result = api.call("example.intent", {
        "appKey": APP_KEY, "refreshToken": OLD_REFRESH, "echo": f"{APP_KEY} {OLD_ACCESS} {OLD_REFRESH} {SIGNATURE}",
    }, verbose=True)

    assert result == payload
    diagnostics = capsys.readouterr().err
    assert "POST " in diagnostics
    assert_clean(diagnostics)
    with pytest.raises(api.AqaraError) as error:
        api.ensure_ok(result)
    assert error.value.code == 42
    assert_clean(str(error.value))


def test_direct_refresh_keeps_payload_and_redacts_verbose_request(monkeypatch, fake_app, capsys):
    payload = {"code": 0, "result": PAIR}
    respond(monkeypatch, payload)

    assert api.refresh_access_token(verbose=True) == payload
    output = capsys.readouterr().err
    assert "POST " in output
    assert_clean(output)
    assert config.load_credentials()["refresh_token"] == NEW_REFRESH


@pytest.mark.parametrize("scope", [nullcontext, redaction.scope])
def test_direct_typed_call_keeps_credentials_through_nested_validation(monkeypatch, fake_app, scope):
    code = "example-private-code"
    respond(monkeypatch, {"code": 42, "message": f"denied {code} {SIGNATURE} {APP_KEY}"})

    with scope():
        with pytest.raises(api.AqaraError) as error:
            api.exchange_auth_code("example-account", code)
        assert "denied [redacted] [redacted] [redacted]" in str(error.value)


def test_concurrent_direct_calls_have_independent_scopes(monkeypatch, fake_app):
    first_ready = Event()
    second_finished = Event()
    credential = "example-first-call-only"

    def request(req, **kwargs):
        if json.loads(req.data)["intent"] == "example.first":
            first_ready.set()
            assert second_finished.wait(5)
        return BytesIO(b'{"code":0}')

    def first_call():
        api.call("example.first", {"appKey": credential})
        return redaction.redact_text(credential)

    def second_call():
        assert first_ready.wait(5)
        try:
            with pytest.raises(api.AqaraError) as error:
                api.ensure_ok({"code": 42, "message": credential, "refreshToken": OLD_REFRESH})
            assert credential in str(error.value)
            assert OLD_REFRESH not in str(error.value)
        finally:
            second_finished.set()

    monkeypatch.setattr(api, "urlopen", request)
    with redaction.scope(), ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(copy_context().run, first_call)
        pool.submit(copy_context().run, second_call).result(timeout=10)
        assert first.result(timeout=10) == redaction.MASK
        assert redaction.redact_text(credential) == credential


def test_network_error_does_not_echo_transport_exception(monkeypatch, fake_app):
    def fail(*args, **kwargs):
        raise URLError(" ".join(SECRETS))

    monkeypatch.setattr(api, "urlopen", fail)
    result = CliRunner().invoke(cli, ["call", "example.intent", "--verbose"])
    assert result.exit_code == 1
    assert "could not reach Aqara" in result.stderr
    assert_clean(result.output)


@pytest.mark.parametrize("source", ["stdin", "env", "argument"])
def test_set_app(monkeypatch, source):
    args = ["auth", "set-app", "--app-id", "example-app", "--key-id", "example-key-id"]
    stdin = None
    if source == "stdin":
        args += ["--app-key-stdin"]
        stdin = APP_KEY + "\n"
    elif source == "env":
        monkeypatch.setenv("AQARA_OPEN_APP_KEY", APP_KEY)
    else:
        args += ["--app-key", APP_KEY]
    result = CliRunner().invoke(cli, args, input=stdin)
    assert result.exit_code == 0, result.output
    assert config.load_credentials()["app_key"] == APP_KEY
    assert ("Warning:" in result.stderr) == (source == "argument")
    assert_clean(result.output)


def test_set_app_parse_error_redacts_legacy_flag_value():
    result = CliRunner().invoke(cli, [
        "auth", "set-app", "--app-key", APP_KEY, "--region", APP_KEY,
    ])
    assert result.exit_code == 2
    assert_clean(result.output)


USAGE_TOKEN = "synthetic-usage-token"
USAGE_JSON = json.dumps({"AQARA_OPEN_ACCESS_TOKEN": USAGE_TOKEN})
REQUEST_CODE_ARGS = ["auth", "request-code", "example-account"]
CALL_ARGS = ["call", "example.intent"]


@pytest.mark.parametrize(("args", "diagnostic"), [
    (REQUEST_CODE_ARGS + [f"--account-type={USAGE_JSON}"], "Invalid value for '--account-type'"),
    (REQUEST_CODE_ARGS + ["--account-type", USAGE_JSON], "Invalid value for '--account-type'"),
    (
        REQUEST_CODE_ARGS + [
            "--account-type", json.dumps({"AQARA_OPEN_ACCESS_TOKEN": USAGE_TOKEN}, indent=2),
        ],
        "Invalid value for '--account-type'",
    ),
    (CALL_ARGS + ["{", USAGE_JSON], "Unexpected command or arguments"),
    (CALL_ARGS + [f"AQARA_OPEN_ACCESS_TOKEN={USAGE_TOKEN}"], "Unexpected command or arguments"),
    (CALL_ARGS + [f'"AQARA_OPEN_APP_KEY":"{USAGE_TOKEN}"'], "Unexpected command or arguments"),
    (CALL_ARGS + [USAGE_JSON], "Unexpected command or arguments"),
    (CALL_ARGS + [USAGE_JSON[:-1]], "Unexpected command or arguments"),
    (CALL_ARGS + [f"--unknown={USAGE_TOKEN}"], "Unknown option"),
    ([USAGE_TOKEN], "No such command."),
])
def test_usage_error_does_not_echo_user_values(args, diagnostic, caplog):
    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 2
    assert "Usage:" in result.stderr
    assert diagnostic in result.stderr
    assert USAGE_TOKEN not in result.stdout
    assert USAGE_TOKEN not in result.stderr
    assert USAGE_TOKEN not in caplog.text


@pytest.mark.parametrize("args", [[], ["auth"], ["room"]])
def test_group_without_command_preserves_click_help(args, monkeypatch):
    runner = CliRunner()
    result = runner.invoke(cli, args, prog_name="aqara")
    monkeypatch.setattr(cli, "main", Group.main.__get__(cli))
    baseline = runner.invoke(cli, args, prog_name="aqara")

    assert result.exit_code == baseline.exit_code == 2
    assert result.stdout == baseline.stdout == ""
    assert result.stderr == baseline.stderr
    assert "Commands:" in result.stderr


@pytest.mark.parametrize(("args", "typo"), [(["auth"], "set-ap"), ([], "devics")])
def test_unknown_command_preserves_click_usage_and_suggestions(args, typo, monkeypatch):
    runner = CliRunner()
    argv = [*args, typo, USAGE_TOKEN]
    result = runner.invoke(cli, argv, prog_name="aqara")
    monkeypatch.setattr(cli, "main", Group.main.__get__(cli))
    baseline = runner.invoke(cli, argv, prog_name="aqara")

    assert result.exit_code == baseline.exit_code == 2
    assert result.stdout == baseline.stdout == ""
    assert result.stderr == baseline.stderr.replace(f"No such command {typo!r}.", "No such command.")
    assert USAGE_TOKEN not in result.stderr


@pytest.mark.parametrize(("args", "raw", "safe", "guidance"), [
    (
        REQUEST_CODE_ARGS + ["--account-typ", USAGE_TOKEN], "--account-typ",
        "Unknown option.", "Did you mean",
    ),
    (
        ["auth", "set-app", "--app-id", "example-app", "--key-id", "example-key-id",
         "--region", USAGE_TOKEN],
        USAGE_TOKEN, f"'{redaction.MASK}'", "'usa', 'cn', 'eu', 'ru', 'kr'",
    ),
])
def test_usage_error_preserves_click_option_guidance(args, raw, safe, guidance, monkeypatch):
    runner = CliRunner()
    result = runner.invoke(cli, args, prog_name="aqara")
    monkeypatch.setattr(cli, "main", Group.main.__get__(cli))
    baseline = runner.invoke(cli, args, prog_name="aqara")
    expected = baseline.stderr
    if raw.startswith("--"):
        for original in (f"No such option {raw!r}.", f"No such option: {raw}"):
            expected = expected.replace(original, safe)
    else:
        expected = expected.replace(repr(raw), safe)

    assert result.exit_code == baseline.exit_code == 2
    assert result.stderr == expected
    assert guidance in result.stderr
    assert USAGE_TOKEN not in result.output


@pytest.mark.parametrize(("args", "guidance"), [
    (["auth", "set-app", "--region"], "Option '--region' requires an argument."),
    (["auth", "set-app", f"--app-key-stdin={USAGE_TOKEN}"],
     "Option '--app-key-stdin' does not take a value."),
])
def test_bad_option_usage_preserves_click_message(args, guidance, monkeypatch):
    runner = CliRunner()
    result = runner.invoke(cli, args, prog_name="aqara")
    monkeypatch.setattr(cli, "main", Group.main.__get__(cli))
    baseline = runner.invoke(cli, args, prog_name="aqara")

    assert result.exit_code == baseline.exit_code == 2
    assert result.stderr == baseline.stderr
    assert guidance in result.stderr
    assert USAGE_TOKEN not in result.output


@pytest.mark.parametrize("key", [
    "AQARA_OPEN_ACCESS_TOKEN", "AQARA_OPEN_REFRESH_TOKEN", "AQARA_OPEN_APP_KEY",
])
@pytest.mark.parametrize("template", ['{key}={token}', '"{key}":"{token}"', 'export {key}={token}'])
def test_prefixed_credential_keys_are_redacted_in_free_text(key, template):
    message = template.format(key=key, token=USAGE_TOKEN)
    with redaction.scope():
        assert redaction.redact_text(message) == template.format(key=key, token=redaction.MASK)


@pytest.mark.parametrize("key", ["appKey", "AQARA_OPEN_APP_KEY"])
def test_inline_redaction_masks_json_escaped_credentials(key):
    quoted_token = json.dumps(f'{USAGE_TOKEN}"synthetic-tail')
    message = f'"{key}":{quoted_token}'
    with redaction.scope():
        assert redaction.redact_text(message) == f'"{key}":"{redaction.MASK}"'


@pytest.mark.parametrize(("value", "masked"), [
    ("'first tail'", "'[redacted]'"),
    ("'first tail\\'", "'[redacted]'"),
    ('"first \\"tail\\""', '"[redacted]"'),
    ('''"first 'tail'"''', '"[redacted]"'),
    ("""'first "tail"'""", "'[redacted]'"),
    ('"first tail', '"[redacted]'),
    ("'first tail", "'[redacted]"),
    ('"first tail\\', '"[redacted]'),
    ('"first tail\\"', '"[redacted]'),
    ("'first tail\\", "'[redacted]"),
    ('"first tail\\\\"', '"[redacted]"'),
])
def test_inline_redaction_handles_quote_styles_and_unterminated_values(value, masked):
    with redaction.scope():
        assert redaction.redact_text(f"app_key={value}") == f"app_key={masked}"


@pytest.mark.parametrize(("value", "masked"), [
    ('"first\nsecond"\nnext line', '"[redacted]"\nnext line'),
    ("'first\r\nsecond'\r\nnext line", "'[redacted]'\r\nnext line"),
    ('"first\\\nsecond', '"[redacted]'),
    ("'first\nsecond", "'[redacted]"),
])
def test_inline_redaction_masks_multiline_credentials(value, masked):
    with redaction.scope():
        assert redaction.redact_text(f"app_key={value}") == f"app_key={masked}"


@pytest.mark.parametrize("separator", ["\n", ", ", " "])
def test_unterminated_inline_quote_does_not_hide_later_credential(separator):
    message = f'app_key="synthetic-key{separator}access_token={USAGE_TOKEN}'
    with redaction.scope():
        payload = json.loads(redaction.dumps({"message": message, "diagnostic": USAGE_TOKEN}))
    assert payload == {
        "message": f'app_key="[redacted]{separator}access_token=[redacted]',
        "diagnostic": "[redacted]",
    }


@pytest.mark.parametrize(("value", "masked"), [
    (r"'it'\''synthetic-tail'", "'[redacted]'"),
    (r"'first\' synthetic-tail'", "'[redacted]'"),
    (r"'it'\''synthetic-tail", "'[redacted]"),
    (r"'first\' synthetic-tail", "'[redacted]"),
])
def test_inline_redaction_masks_escaped_apostrophe(value, masked):
    with redaction.scope():
        assert redaction.redact_text(f"AQARA_OPEN_APP_KEY={value}") == f"AQARA_OPEN_APP_KEY={masked}"


def test_complete_file_pair_overrides_stale_environment_and_refreshes_in_process(
    monkeypatch, fake_app,
):
    config.update_credentials(app_key="stored-app-key", access_token=NEW_ACCESS, refresh_token=NEW_REFRESH)
    requests = []
    responses = iter((
        {"code": 108},
        {"code": 0, "result": {"accessToken": "rotated-access"}},
        {"code": 0},
    ))

    def request(req, **kwargs):
        requests.append(req)
        return BytesIO(json.dumps(next(responses)).encode())

    monkeypatch.setattr(api, "urlopen", request)
    result = CliRunner().invoke(cli, ["call", "example.intent", "--verbose"])
    assert result.exit_code == 0, result.output
    assert requests[0].get_header("Accesstoken") == NEW_ACCESS
    assert json.loads(requests[1].data)["data"]["refreshToken"] == NEW_REFRESH
    assert requests[2].get_header("Accesstoken") == "rotated-access"
    assert config.load_credentials()["refresh_token"] == NEW_REFRESH
    assert api._load_env()["AQARA_OPEN_APP_KEY"] == APP_KEY
    assert_clean(result.output)


def test_incomplete_file_pair_keeps_environment_first(fake_app):
    config.update_credentials(access_token=NEW_ACCESS)
    env = api._load_env()
    assert env["AQARA_OPEN_ACCESS_TOKEN"] == OLD_ACCESS
    assert env["AQARA_OPEN_REFRESH_TOKEN"] == OLD_REFRESH


@pytest.mark.parametrize("payload, code", [
    ({"code": 0, "result": PAIR}, 0),
    ({"code": 0, "result": {"refreshToken": NEW_REFRESH}}, 1),
    ({"code": 12, "message": " ".join(SECRETS), "result": PAIR}, 1),
])
def test_launchd_log_only_has_summary(monkeypatch, tmp_path, fake_app, payload, code):
    from subprocess import CompletedProcess

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr("shutil.which", lambda _: "/example/bin/aqara")
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: CompletedProcess([], 0, "", ""))
    log_file = tmp_path / "Library/Logs/aqara-cli/refresh.log"
    log_file.parent.mkdir(parents=True)
    log_file.write_text(json.dumps({"response": PAIR}, indent=2) + "\n")
    log_file.chmod(0o644)
    config.update_credentials(access_token=OLD_ACCESS, refresh_token=OLD_REFRESH)
    installed = CliRunner().invoke(cli, ["auth", "install-refresher"])
    assert installed.exit_code == 0, installed.output
    plist = plistlib.loads(Path(json.loads(installed.stdout)["plist_path"]).read_bytes())
    assert "StandardOutPath" not in plist
    assert "StandardErrorPath" not in plist
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
    assert log_file.read_text() == ""

    # A replaced log must be secured again at run time.
    log_file.chmod(0o644)
    respond(monkeypatch, payload)
    refreshed = CliRunner().invoke(cli, plist["ProgramArguments"][1:])
    assert refreshed.exit_code == code
    assert refreshed.stderr == ""
    assert refreshed.stdout == ""
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
    assert_clean(log_file.read_text())
    status = CliRunner().invoke(cli, ["auth", "status"])
    assert status.exit_code == 0, status.output
    assert_clean(status.output)
    summary = json.loads(json.loads(status.stdout)["log_tail"])
    assert summary == json.loads(log_file.read_text())
    if code == 0:
        assert set(summary) == {"timestamp", "refreshed", "expires_in"}
        assert summary["expires_in"] == 3600
        assert config.load_credentials()["access_token"] == NEW_ACCESS
    else:
        assert set(summary) == {"timestamp", "refreshed", "error_code", "error_message"}
        assert summary["error_code"] == (payload["code"] or None)


@pytest.mark.parametrize("shape", ["flat", "flat-null", "nested", "malformed", "server-error", "oauth-error"])
@pytest.mark.parametrize("no_save", [False, True])
def test_browser_flow_redacts_response(monkeypatch, fake_app, shape, no_save):
    from http import server
    from urllib.parse import parse_qs, urlsplit

    state = None

    def open_browser(url):
        nonlocal state
        state = parse_qs(urlsplit(url).query)["state"][0]

    class FakeServer:
        def __init__(self, address, handler_type):
            self.handler = object.__new__(handler_type)

        def handle_request(self):
            self.handler.path = f"/callback?state={state}&code=example-code"
            self.handler.send_response = lambda *args: None
            self.handler.send_header = lambda *args: None
            self.handler.end_headers = lambda: None
            self.handler.wfile = BytesIO()
            self.handler.do_GET()

        def server_close(self):
            pass

    token_result = {
        "access_token": NEW_ACCESS, "refresh_token": NEW_REFRESH,
        "openId": f"echo {NEW_REFRESH} {APP_KEY}",
    }
    payload = token_result if shape == "flat" else {"result": token_result}
    if shape == "flat-null":
        payload = {**token_result, "result": None}
    elif shape == "server-error":
        payload = {**token_result, "result": None, "code": 42, "message": " ".join(SECRETS)}
    elif shape == "oauth-error":
        payload = {**token_result, "error": "invalid_grant", "error_description": " ".join(SECRETS)}
    raw = " ".join(SECRETS).encode() if shape == "malformed" else json.dumps(payload).encode()
    monkeypatch.setattr(server, "HTTPServer", FakeServer)
    monkeypatch.setattr("webbrowser.open", open_browser)
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: BytesIO(raw))
    args = ["auth", "browser-flow"] + (["--no-save"] if no_save else [])
    result = CliRunner().invoke(cli, args)
    assert_clean(result.stderr)
    if shape in {"malformed", "server-error", "oauth-error"}:
        if shape == "server-error":
            assert "code=42" in result.stderr
        if shape == "oauth-error":
            assert "rejected" in result.stderr
        assert result.exit_code == 1
        assert_clean(result.stdout)
        assert not config.CREDENTIALS_FILE.exists()
        return

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    if no_save:
        assert payload.pop("access_token") == NEW_ACCESS
        assert payload.pop("refresh_token") == NEW_REFRESH
        assert not config.CREDENTIALS_FILE.exists()
    else:
        assert config.load_credentials()["refresh_token"] == NEW_REFRESH
    assert_clean(json.dumps(payload))


def test_explicit_token_output_cannot_export_app_key_or_signature(monkeypatch, fake_app):
    respond(monkeypatch, {"code": 0, "result": {"accessToken": APP_KEY, "refreshToken": SIGNATURE}})
    result = CliRunner().invoke(cli, ["auth", "get-token", "example-account", "code", "--no-save"])
    assert result.exit_code == 0, result.output
    assert_clean(result.output)


@pytest.mark.parametrize("intent", ["config.auth.refreshToken", "Config.Auth.RefreshToken"])
def test_raw_refresh_refuses_to_rotate_without_saving(intent):
    result = CliRunner().invoke(cli, ["call", intent])
    assert result.exit_code == 1
    assert "Use `aqara refresh`" in result.stderr
    assert not config.CREDENTIALS_FILE.exists()


@pytest.mark.parametrize("configured", [False, True])
def test_info_uses_booleans_for_presence(monkeypatch, configured):
    if configured:
        config.update_credentials(
            app_id="example-app", key_id="example-key-id", app_key=APP_KEY,
            access_token=OLD_ACCESS, refresh_token=OLD_REFRESH,
        )
        respond(monkeypatch, {"code": 0})
    result = CliRunner().invoke(cli, ["info"])
    assert result.exit_code == 0, result.output
    presence = json.loads(result.stdout)["credentials_present"]
    assert set(presence) == set(api.ENV_KEYS)
    for key in ("AQARA_OPEN_APP_KEY", "AQARA_OPEN_ACCESS_TOKEN", "AQARA_OPEN_REFRESH_TOKEN"):
        assert presence[key] is configured
    assert_clean(result.output)


def test_raw_get_token_redacts_auth_code(monkeypatch, fake_app):
    auth_code = "example-verification-code"

    def request(req, **kwargs):
        body = json.loads(req.data)
        assert body["data"]["authCode"] == auth_code
        return BytesIO(json.dumps({"code": 0, "message": f"echo {auth_code}", "result": PAIR}).encode())

    monkeypatch.setattr(api, "urlopen", request)
    result = CliRunner().invoke(cli, [
        "call", "config.auth.getToken", "-v", "--data", json.dumps({"authCode": auth_code}),
    ])
    assert result.exit_code == 0, result.output
    assert auth_code not in result.output
    assert "[redacted]" in result.stderr
    assert_clean(result.output)


def test_http_status_is_visible_without_http_reason(monkeypatch, fake_app):
    from urllib.error import HTTPError

    def fail(req, **kwargs):
        raise HTTPError(req.full_url, 503, " ".join(SECRETS), {}, None)

    monkeypatch.setattr(api, "urlopen", fail)
    result = CliRunner().invoke(cli, ["call", "example.intent"])
    assert result.exit_code == 1
    assert "HTTP 503" in result.stderr
    assert_clean(result.output)
    refresh_result = CliRunner().invoke(cli, ["refresh"])
    assert refresh_result.exit_code == 1
    summary = json.loads(refresh_result.stdout)
    assert summary["error_code"] == 503
    assert summary["error_message"] == api.AqaraHTTPError.summary
    assert_clean(refresh_result.output)


def test_scheduled_refresh_creates_private_log_directory(monkeypatch, fake_app):
    assert list(Path.home().iterdir()) == []
    log_file = _refresh_log_path()
    respond(monkeypatch, {"code": 0, "result": PAIR})

    result = CliRunner().invoke(cli, ["refresh", "--scheduled"])

    assert result.exit_code == 0, result.output
    assert config.load_credentials()["access_token"] == NEW_ACCESS
    assert json.loads(log_file.read_text())["refreshed"] is True
    assert stat.S_IMODE(log_file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600


def test_scheduled_refresh_refuses_symlinked_log_directory(monkeypatch, fake_app, tmp_path):
    log_file = _refresh_log_path()
    target = tmp_path / "target"
    target.mkdir()
    log_file.parent.parent.mkdir(parents=True)
    log_file.parent.symlink_to(target, target_is_directory=True)
    respond(monkeypatch, {"code": 0, "result": PAIR})

    result = CliRunner().invoke(cli, ["refresh", "--scheduled"])

    assert result.exit_code == 1
    assert "refresh log" in result.stderr
    assert not config.CREDENTIALS_FILE.exists()
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("problem", ["chmod", "symlink", "fifo"])
@pytest.mark.parametrize("scheduled", [False, True])
def test_unusable_log_only_blocks_scheduled_refresh(monkeypatch, fake_app, tmp_path, problem, scheduled):
    monkeypatch.setattr("sys.platform", "darwin")
    log_file = _refresh_log_path()
    log_file.parent.mkdir(parents=True)
    target = tmp_path / "untouched"
    if problem == "chmod":
        log_file.touch()

        def fail_chmod(fd, mode):
            raise PermissionError("synthetic chmod failure")

        monkeypatch.setattr(os, "fchmod", fail_chmod)
    elif problem == "symlink":
        target.write_text("untouched")
        target.chmod(0o644)
        log_file.symlink_to(target)
    else:
        os.mkfifo(log_file)

    respond(monkeypatch, {"code": 0, "result": PAIR})
    args = ["refresh", "--scheduled"] if scheduled else ["refresh"]
    result = CliRunner().invoke(cli, args)

    assert "refresh log" in result.stderr
    if scheduled:
        assert result.exit_code == 1
        assert not config.CREDENTIALS_FILE.exists()
    else:
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["refreshed"] is True
        assert config.load_credentials()["access_token"] == NEW_ACCESS
    if problem == "symlink":
        assert target.read_text() == "untouched"
        assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_first_safe_refresh_scrubs_legacy_log_and_retains_safe_records(monkeypatch, tmp_path, fake_app):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("sys.platform", "darwin")
    log_file = tmp_path / "Library/Logs/aqara-cli/refresh.log"
    log_file.parent.mkdir(parents=True)
    old_summary = {"timestamp": "2026-12-20T12:00:00+00:00", "refreshed": True, "expires_in": 3600}
    log_file.write_text(json.dumps(PAIR, indent=2) + "\n" + json.dumps(old_summary) + "\n")
    log_file.chmod(0o644)
    respond(monkeypatch, {"code": 0, "result": PAIR})

    with log_file.open("a") as launchd_output:
        result = CliRunner().invoke(cli, ["refresh"])
        assert result.exit_code == 0, result.output
        launchd_output.write(result.stdout)

    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
    log_text = log_file.read_text()
    assert_clean(log_text)
    assert [json.loads(line) for line in log_text.splitlines()] == [
        old_summary, json.loads(result.stdout),
    ]


def test_home_and_default_refresh_log_resolve_inside_test_directory(tmp_path):
    home = tmp_path / "home"
    assert Path.home().resolve() == home.resolve()
    assert Path("~").expanduser().resolve() == home.resolve()
    assert _refresh_log_path().resolve().is_relative_to(home.resolve())
    assert config.CREDENTIALS_FILE.resolve().is_relative_to(tmp_path.resolve())


def test_refresh_rewrites_validated_log_line_with_duplicate_keys(monkeypatch, fake_app):
    monkeypatch.setattr("sys.platform", "darwin")
    log_file = _refresh_log_path()
    log_file.parent.mkdir(parents=True)
    summary = {"timestamp": "2026-12-20T12:00:00+00:00", "refreshed": True, "expires_in": 3600}
    # The later expiry wins during decoding. The earlier value must not survive in the log.
    log_file.write_text(f'{{"expires_in": {json.dumps(OLD_REFRESH)}, ' + json.dumps(summary)[1:] + "\n")
    respond(monkeypatch, {"code": 0, "result": PAIR})

    result = CliRunner().invoke(cli, ["refresh"])

    assert result.exit_code == 0, result.output
    log_text = log_file.read_text()
    assert_clean(log_text)
    assert log_text.count('"expires_in"') == 1
    assert json.loads(log_text) == summary


def test_get_token_keeps_stored_refresh_token_if_response_omits_it(monkeypatch, fake_app):
    config.update_credentials(access_token=OLD_ACCESS, refresh_token=OLD_REFRESH)
    monkeypatch.setenv("AQARA_OPEN_REFRESH_TOKEN", "stale-export")
    respond(monkeypatch, {"code": 0, "result": {"accessToken": NEW_ACCESS}})

    result = CliRunner().invoke(cli, ["auth", "get-token", "example-account", "example-code"])

    assert result.exit_code == 0, result.output
    assert_clean(result.output)
    assert api._load_env()["AQARA_OPEN_ACCESS_TOKEN"] == NEW_ACCESS
    assert api._load_env()["AQARA_OPEN_REFRESH_TOKEN"] == OLD_REFRESH


def test_access_only_bootstrap_reports_that_exported_access_token_still_wins(monkeypatch, fake_app):
    respond(monkeypatch, {"code": 0, "result": {"accessToken": NEW_ACCESS}})

    result = CliRunner().invoke(cli, ["auth", "get-token", "example-account", "example-code"])

    assert result.exit_code == 0, result.output
    assert_clean(result.output)
    status = json.loads(result.stdout)
    assert status["access_token_saved"] is True
    assert status["access_token_active"] is False
    assert "exported access token still takes precedence" in status["next"]
    assert "unset AQARA_OPEN_ACCESS_TOKEN aqara_open_access_token" in status["next"]
    assert config.load_credentials()["access_token"] == NEW_ACCESS
    assert api._load_env()["AQARA_OPEN_ACCESS_TOKEN"] == OLD_ACCESS
    monkeypatch.delenv("AQARA_OPEN_ACCESS_TOKEN")
    assert api._load_env()["AQARA_OPEN_ACCESS_TOKEN"] == NEW_ACCESS


def test_numeric_auth_code_is_redacted_in_response_echoes(monkeypatch, fake_app):
    code = 123456
    respond(monkeypatch, {
        "code": 0,
        "result": {"authCode": code, "numeric_echo": code, "text_echo": f"echo {code}"},
    })

    result = CliRunner().invoke(cli, ["call", "example.intent"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)["result"]
    assert payload["authCode"] == payload["numeric_echo"] == "[redacted]"
    assert payload["text_echo"] == "echo [redacted]"
    assert str(code) not in result.output


def test_access_only_first_bootstrap_requires_reauthorization_for_refresher(monkeypatch, fake_app):
    monkeypatch.delenv("AQARA_OPEN_ACCESS_TOKEN")
    monkeypatch.delenv("AQARA_OPEN_REFRESH_TOKEN")
    monkeypatch.setattr("sys.platform", "darwin")
    respond(monkeypatch, {"code": 0, "result": {"accessToken": NEW_ACCESS}})

    result = CliRunner().invoke(cli, ["auth", "get-token", "example-account", "example-code"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["access_token_active"] is True
    assert payload["refresh_token_saved"] is False
    next_step = payload["next"]
    assert "or sign in again with `aqara auth browser-flow`" in next_step
    assert "install-refresher" not in next_step

    install = CliRunner().invoke(cli, ["auth", "install-refresher"])
    assert install.exit_code == 1
    assert install.stderr.strip() == f"Error: {next_step}"
    assert not _refresh_log_path().exists()
    assert not (Path.home() / "Library" / "LaunchAgents").exists()


def test_install_refresher_rejects_shell_only_refresh_token(monkeypatch, fake_app):
    monkeypatch.setattr("sys.platform", "darwin")

    result = CliRunner().invoke(cli, ["auth", "install-refresher"])

    assert result.exit_code == 1
    assert "No refresh token is saved in credentials.json" in result.stderr
    assert "aqara auth get-token" in result.stderr
    assert_clean(result.output)
    assert not _refresh_log_path().exists()
    assert not (Path.home() / "Library" / "LaunchAgents").exists()
