import json
import plistlib
import stat
from io import BytesIO
from pathlib import Path
from urllib.error import URLError

import pytest
from click.testing import CliRunner

from aqara_cli import api, config
from aqara_cli.main import cli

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
    installed = CliRunner().invoke(cli, ["auth", "install-refresher"])
    assert installed.exit_code == 0, installed.output
    plist = plistlib.loads(Path(json.loads(installed.stdout)["plist_path"]).read_bytes())
    assert plist["StandardOutPath"] == plist["StandardErrorPath"] == str(log_file)
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600

    respond(monkeypatch, payload)
    refreshed = CliRunner().invoke(cli, plist["ProgramArguments"][1:])
    assert refreshed.exit_code == code
    assert refreshed.stderr == ""
    assert_clean(refreshed.stdout)
    with log_file.open("a") as log:
        log.write(refreshed.stdout + refreshed.stderr)
    status = CliRunner().invoke(cli, ["auth", "status"])
    assert status.exit_code == 0, status.output
    assert_clean(status.output)
    summary = json.loads(json.loads(status.stdout)["log_tail"])
    assert summary == json.loads(refreshed.stdout)
    if code == 0:
        assert set(summary) == {"timestamp", "refreshed", "expires_in"}
        assert summary["expires_in"] == 3600
        assert config.load_credentials()["access_token"] == NEW_ACCESS
    else:
        assert set(summary) == {"timestamp", "refreshed", "error_code", "error_message"}
        assert summary["error_code"] == (payload["code"] or None)


@pytest.mark.parametrize("shape", ["flat", "nested", "malformed"])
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
    raw = " ".join(SECRETS).encode() if shape == "malformed" else json.dumps(payload).encode()
    monkeypatch.setattr(server, "HTTPServer", FakeServer)
    monkeypatch.setattr("webbrowser.open", open_browser)
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: BytesIO(raw))
    args = ["auth", "browser-flow"] + (["--no-save"] if no_save else [])
    result = CliRunner().invoke(cli, args)
    assert_clean(result.stderr)
    if shape == "malformed":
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
