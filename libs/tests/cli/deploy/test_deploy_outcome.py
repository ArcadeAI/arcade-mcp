"""What ``arcade deploy`` says once a rollout settles, against a stand-in Engine over HTTP."""

import json
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from arcade_cli import deploy
from arcade_cli.context import ARCADE_API_KEY_ENV, ARCADE_URL_ENV
from arcade_core.config_model import AuthConfig, Config, ContextConfig, UserConfig

SECRET = "hunter2-hunter2-hunter2"  # noqa: S105


class StandInEngine:
    """Answers ``GET .../status`` with ``status`` and records every request."""

    def __init__(self) -> None:
        self.status: dict[str, Any] = {"status": "running"}
        self.requests: list[tuple[str, str]] = []
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                engine.requests.append((self.command, self.path))
                body = json.dumps(engine.status).encode() if self.path.endswith("/status") else b""
                self.send_response(200 if body else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = _answer

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def engine() -> Iterator[StandInEngine]:
    stand_in = StandInEngine()
    yield stand_in
    stand_in.close()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ARCADE_WORK_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def api_key(engine: StandInEngine, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ARCADE_URL_ENV, engine.url)
    monkeypatch.setenv(ARCADE_API_KEY_ENV, "ci-key")


def log_in(monkeypatch: pytest.MonkeyPatch, **config: Any) -> None:
    monkeypatch.delenv(ARCADE_URL_ENV, raising=False)
    monkeypatch.delenv(ARCADE_API_KEY_ENV, raising=False)
    Config(
        auth=AuthConfig(access_token="t", refresh_token="r", expires_at="2999-01-01T00:00:00"),  # noqa: S106
        user=UserConfig(email="dev@example.com"),
        context=ContextConfig(
            org_id="org_123", org_name="Acme", project_id="proj_456", project_name="Default"
        ),
        **config,
    ).save_to_file()
    monkeypatch.setattr(deploy, "get_auth_headers", lambda: {})


def rollout(engine: StandInEngine, name: str = "srv", secrets: tuple[str, ...] = ()) -> None:
    known = {"secrets": secrets} if secrets else {}
    deploy.watch_rollout(engine.url, name, False, False, **known)


@pytest.mark.usefixtures("api_key")
class TestFailureReason:
    @pytest.mark.parametrize(
        "status, headline",
        [
            ("failed", "✗ Deployment failed."),
            ("degraded", "✗ Deployment degraded. The previous release is still serving."),
        ],
    )
    def test_the_reason_is_printed_under_the_outcome(
        self,
        engine: StandInEngine,
        capsys: pytest.CaptureFixture[str],
        status: str,
        headline: str,
    ) -> None:
        engine.status = {
            "status": status,
            "error": "The server exited with code 1.\nTraceback:\n  File 'server.py'\n",
        }

        with pytest.raises(ValueError, match=f"'srv' ended in status '{status}'"):
            rollout(engine)

        assert capsys.readouterr().out.endswith(
            f"{headline}\n\nReason:\n"
            "  The server exited with code 1.\n  Traceback:\n    File 'server.py'\n"
        )

    def test_a_reason_reads_exactly_as_the_server_wrote_it(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lines = ["[/bold] pip install 'mcp[cli]' :boom: [red]", "x" * 300]
        engine.status = {"status": "failed", "error": "\n".join(lines)}

        with pytest.raises(ValueError):
            rollout(engine)

        output = capsys.readouterr().out
        assert [f"  {line}" for line in lines] == output.splitlines()[-2:]

    def test_terminal_control_sequences_are_dropped(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        engine.status = {
            "status": "failed",
            "error": "\x1b[31merror\x1b[0m: no\x1b[2J module\r\n\x1b]0;title\x07next\u009b2J",
        }

        with pytest.raises(ValueError):
            rollout(engine)

        output = capsys.readouterr().out
        assert "  error: no module\n" in output
        assert not {"\x1b", "\x07", "\u009b", "\r"} & set(output)

    @pytest.mark.parametrize("error", [{}, {"error": ""}, {"error": " \n"}, {"error": None}])
    def test_without_a_reason_it_points_to_the_logs(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str], error: dict[str, Any]
    ) -> None:
        engine.status = {"status": "failed", **error}

        with pytest.raises(ValueError):
            rollout(engine)

        output = capsys.readouterr().out
        assert output.endswith("✗ Deployment failed. Check logs for details.\n")
        assert "Reason" not in output


@pytest.mark.usefixtures("api_key")
class TestSecretsInTheReason:
    def reason(
        self,
        engine: StandInEngine,
        capsys: pytest.CaptureFixture[str],
        error: str,
        *secrets: str,
    ) -> str:
        engine.status = {"status": "failed", "error": error}
        with pytest.raises(ValueError):
            rollout(engine, secrets=secrets)
        return capsys.readouterr().out.split("Reason:\n")[1]

    def test_a_sent_secret_is_redacted(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        output = self.reason(engine, capsys, f"bad url postgres://u:{SECRET}@db/x", SECRET)

        assert output == "  bad url postgres://u:[REDACTED]@db/x\n"

    def test_a_secret_that_contains_another_is_redacted_whole(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        output = self.reason(engine, capsys, f"key {SECRET}-extra", SECRET, f"{SECRET}-extra")

        assert output == "  key [REDACTED]\n"

    def test_a_short_secret_is_redacted_only_where_it_stands_alone(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        output = self.reason(engine, capsys, "PIN=4821: refused, id 14821b", "4821")

        assert output == "  PIN=[REDACTED]: refused, id 14821b\n"

    def test_part_of_a_multi_line_secret_is_redacted(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        key = "-----BEGIN KEY-----\r\nMIIEvQIBADANBg\r\nkqhkiG9w0BAQEF\r\n-----END KEY-----\n"

        output = self.reason(engine, capsys, "kqhkiG9w0BAQEF\n-----END KEY-----\nbad key", key)

        assert output == "  [REDACTED]\n  [REDACTED]\n  bad key\n"

    def test_a_secret_split_by_colour_codes_is_redacted(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        colored = f"{SECRET[:5]}\x1b[31m{SECRET[5:]}"

        assert self.reason(engine, capsys, colored, SECRET) == "  [REDACTED]\n"

    def test_an_empty_or_tiny_secret_changes_nothing(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self.reason(engine, capsys, "exit code 1", "", " ", "1") == "  exit code 1\n"


SIGN_IN = {"status": "running", "authorization_required": True}
NEEDS_SIGN_IN = "This server needs a sign-in before its tools are available."


class TestSignIn:
    def test_a_logged_in_deploy_links_to_the_servers_page(
        self,
        engine: StandInEngine,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        log_in(monkeypatch, engine_url=engine.url)
        engine.status = SIGN_IN

        rollout(engine)

        output = capsys.readouterr().out
        assert "✓ Deployment successful! Server is running." in output
        assert NEEDS_SIGN_IN in output
        assert output.splitlines()[-1] == (
            f"  {engine.url}/dashboard/orgs/org_123/projects/proj_456/servers/srv"
        )

    def test_a_self_hosted_dashboard_is_used_for_its_own_engine(
        self,
        engine: StandInEngine,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        log_in(
            monkeypatch,
            kind="self_hosted",
            engine_url=engine.url,
            dashboard_url="https://dashboard.example.com/",
        )
        engine.status = SIGN_IN

        rollout(engine)

        assert (
            "  https://dashboard.example.com/orgs/org_123/projects/proj_456/servers/srv\n"
            in capsys.readouterr().out
        )

    def test_the_contexts_dashboard_is_not_used_for_another_engine(
        self,
        engine: StandInEngine,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        log_in(
            monkeypatch,
            kind="self_hosted",
            engine_url="https://engine.example.com",
            dashboard_url="https://dashboard.example.com",
        )
        engine.status = SIGN_IN

        rollout(engine)

        output = capsys.readouterr().out
        assert "dashboard.example.com" not in output
        assert f"  {engine.url}/dashboard/orgs/org_123/projects/proj_456/servers/srv\n" in output

    @pytest.mark.usefixtures("api_key")
    def test_an_api_key_deploy_says_which_project_to_open(
        self, engine: StandInEngine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A saved login's project is not the API key's.
        Config(
            context=ContextConfig(
                org_id="org_123", org_name="Acme", project_id="proj_456", project_name="Default"
            )
        ).save_to_file()
        engine.status = SIGN_IN

        rollout(engine)

        output = capsys.readouterr().out
        assert NEEDS_SIGN_IN in output
        assert f"  {engine.url}/dashboard/servers/srv\n" in output
        assert "switch to the one this API key belongs to" in output
        assert "org_123" not in output

    @pytest.mark.usefixtures("api_key")
    def test_the_server_name_cannot_change_the_link(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        engine.status = SIGN_IN

        rollout(engine, name="my server")

        assert "/dashboard/servers/my%20server\n" in capsys.readouterr().out

    @pytest.mark.usefixtures("api_key")
    def test_the_cli_only_reads(self, engine: StandInEngine) -> None:
        engine.status = SIGN_IN

        rollout(engine)

        assert {method for method, _ in engine.requests} == {"GET"}
        assert not [path for _, path in engine.requests if "authorize" in path]

    @pytest.mark.usefixtures("api_key")
    @pytest.mark.parametrize(
        "field",
        [{}, {"authorization_required": False}, {"authorization_required": None}],
    )
    def test_otherwise_the_deploy_ends_as_before(
        self, engine: StandInEngine, capsys: pytest.CaptureFixture[str], field: dict[str, Any]
    ) -> None:
        engine.status = {"status": "running", **field}

        rollout(engine)

        assert capsys.readouterr().out.endswith("✓ Deployment successful! Server is running.\n")
