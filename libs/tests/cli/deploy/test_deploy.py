import base64
import io
import socket
import subprocess
import tarfile
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import jwt
import psutil
import pytest
from arcade_cli.deploy import (
    DEPLOY_TIMEOUT_SECONDS,
    _worker_auth_headers,
    create_package_archive,
    deploy_server_to_engine,
    fetch_oauth_callback_url,
    get_required_secrets,
    get_server_info,
    start_server_process,
    update_deployment,
    verify_server_and_get_metadata,
    wait_for_health,
)

WORKER_SECRET = "test-worker-secret-at-least-32-bytes"

# Fixtures


@pytest.fixture
def test_dir() -> Path:
    """Return the path to the test directory."""
    return Path(__file__).parent


@pytest.fixture
def valid_server_dir(test_dir: Path) -> Path:
    """Return the path to the valid server directory."""
    return test_dir / "test_servers" / "valid_server"


@pytest.fixture
def valid_server_path(valid_server_dir: Path) -> str:
    """Return the path to the valid server entrypoint."""
    return str(valid_server_dir / "server.py")


@pytest.fixture
def invalid_server_path(test_dir: Path) -> str:
    """Return the path to the invalid server entrypoint."""
    return str(test_dir / "test_servers" / "invalid_server" / "server.py")


@pytest.fixture
def tmp_project_dir(tmp_path: Path) -> Path:
    """Create a temporary project directory with pyproject.toml."""
    project_dir = tmp_path / "test_project"
    project_dir.mkdir()

    # Create a basic pyproject.toml
    pyproject_content = """[build-system]
requires = ["setuptools>=61", "wheel"]
build-backend = "setuptools.build_meta"

[project]
name = "test_project"
version = "0.1.0"
description = "Test project"
requires-python = ">=3.10"
"""
    (project_dir / "pyproject.toml").write_text(pyproject_content, encoding="utf-8")
    return project_dir


@pytest.fixture
def reserved_unreachable_local_url():
    """Yield a localhost URL that is guaranteed not to have an HTTP listener.

    Keeps a TCP socket bound (without listen()) so no other process can claim
    the port during the test, avoiding flaky collisions with long-lived local
    dev servers.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        yield f"http://127.0.0.1:{port}"


# Tests for create_package_archive


def test_create_package_archive_success(valid_server_dir: Path) -> None:
    """Test creating an archive from a valid directory."""
    archive_base64 = create_package_archive(valid_server_dir)

    # Verify it returns a base64-encoded string
    assert isinstance(archive_base64, str)
    assert len(archive_base64) > 0

    # Decode and verify the archive can be extracted
    archive_bytes = base64.b64decode(archive_base64)
    byte_stream = io.BytesIO(archive_bytes)

    with tarfile.open(fileobj=byte_stream, mode="r:gz") as tar:
        members = tar.getmembers()
        filenames = [m.name for m in members]

        # Verify expected files are present
        assert any("server.py" in name for name in filenames)
        assert any("pyproject.toml" in name for name in filenames)


def test_create_package_archive_nonexistent_dir(tmp_path: Path) -> None:
    """Test that archiving a non-existent directory raises ValueError."""
    nonexistent_dir = tmp_path / "does_not_exist"

    with pytest.raises(ValueError, match="Package directory not found"):
        create_package_archive(nonexistent_dir)


def test_create_package_archive_file_not_dir(tmp_path: Path) -> None:
    """Test that archiving a file instead of directory raises ValueError."""
    test_file = tmp_path / "test_file.txt"
    test_file.write_text("test content", encoding="utf-8")

    with pytest.raises(ValueError, match="Package path must be a directory"):
        create_package_archive(test_file)


def test_create_package_archive_excludes_files(tmp_path: Path) -> None:
    """Test that certain files are excluded from the archive."""
    test_dir = tmp_path / "test_project"
    test_dir.mkdir()

    # Create files that should be excluded
    (test_dir / ".hidden").write_text("hidden", encoding="utf-8")
    (test_dir / "__pycache__").mkdir()
    (test_dir / "__pycache__" / "cache.pyc").write_text("cache", encoding="utf-8")
    (test_dir / "requirements.lock").write_text("lock", encoding="utf-8")
    (test_dir / "dist").mkdir()
    (test_dir / "dist" / "package.tar.gz").write_text("dist", encoding="utf-8")
    (test_dir / "build").mkdir()
    (test_dir / "build" / "lib").write_text("build", encoding="utf-8")

    # Create files that should be included
    (test_dir / "main.py").write_text("main", encoding="utf-8")
    (test_dir / "pyproject.toml").write_text("project", encoding="utf-8")

    archive_base64 = create_package_archive(test_dir)
    archive_bytes = base64.b64decode(archive_base64)
    byte_stream = io.BytesIO(archive_bytes)

    with tarfile.open(fileobj=byte_stream, mode="r:gz") as tar:
        members = tar.getmembers()
        filenames = [m.name for m in members]

        # Verify excluded files are not present
        assert not any(".hidden" in name for name in filenames)
        assert not any("__pycache__" in name for name in filenames)
        assert not any(".lock" in name for name in filenames)
        assert not any("dist" in name for name in filenames)
        assert not any("build" in name for name in filenames)

        # Verify included files are present
        assert any("main.py" in name for name in filenames)
        assert any("pyproject.toml" in name for name in filenames)


# Tests for wait_for_health


def test_wait_for_health_success(valid_server_path: str, capsys) -> None:
    """Test waiting for a healthy server."""
    process, port = start_server_process(
        valid_server_path, debug=False, worker_secret=WORKER_SECRET
    )
    base_url = f"http://127.0.0.1:{port}"

    try:
        wait_for_health(base_url, process, timeout=10)
    finally:
        # Clean up
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_wait_for_health_process_dies(valid_server_path: str) -> None:
    """Test handling when process dies during health check."""
    process, port = start_server_process(
        valid_server_path, debug=False, worker_secret=WORKER_SECRET
    )
    base_url = f"http://127.0.0.1:{port}"

    # Kill the process immediately
    process.kill()
    process.wait()

    # Mock process object to pass to wait_for_health
    with pytest.raises(ValueError):
        wait_for_health(base_url, process, timeout=2)


# Tests for get_server_info


def test_get_server_info_success(valid_server_path: str, capsys) -> None:
    """Test extracting server info from a running server."""
    process, port = start_server_process(
        valid_server_path, debug=False, worker_secret=WORKER_SECRET
    )
    base_url = f"http://127.0.0.1:{port}"

    try:
        # Wait for server to be healthy first
        wait_for_health(base_url, process, timeout=10)

        server_name, server_version = get_server_info(base_url)

        assert server_name == "simpleserver"
        assert server_version == "1.0.0"
    finally:
        # Clean up
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_get_server_info_invalid_url(reserved_unreachable_local_url: str) -> None:
    """Test that invalid URL raises ValueError."""
    invalid_url = reserved_unreachable_local_url

    with pytest.raises(ValueError):
        get_server_info(invalid_url)


# Tests for get_required_secrets


def test_get_required_secrets_with_secrets(valid_server_path: str, capsys) -> None:
    """Test extracting required secrets from server tools."""
    process, port = start_server_process(
        valid_server_path, debug=False, worker_secret=WORKER_SECRET
    )
    base_url = f"http://127.0.0.1:{port}"

    try:
        # Wait for server to be healthy first
        wait_for_health(base_url, process, timeout=10)

        secrets = get_required_secrets(
            base_url, "simpleserver", "1.0.0", debug=True, worker_secret=WORKER_SECRET
        )
        assert "MY_SECRET_KEY" in secrets
    finally:
        # Clean up
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_get_required_secrets_no_secrets(valid_server_path: str) -> None:
    """Test getting secrets returns set even when checking actual tools."""
    process, port = start_server_process(
        valid_server_path, debug=False, worker_secret=WORKER_SECRET
    )
    base_url = f"http://127.0.0.1:{port}"

    try:
        # Wait for server to be healthy first
        wait_for_health(base_url, process, timeout=10)

        secrets = get_required_secrets(
            base_url, "simpleserver", "1.0.0", debug=False, worker_secret=WORKER_SECRET
        )

        assert len(secrets) == 1
    finally:
        # Clean up
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_get_required_secrets_invalid_url(reserved_unreachable_local_url: str) -> None:
    """Test that invalid URL raises ValueError."""
    invalid_url = reserved_unreachable_local_url

    with pytest.raises(
        ValueError, match="Failed to extract tool secrets from /worker/tools endpoint"
    ):
        get_required_secrets(invalid_url, "test", "1.0.0", worker_secret=WORKER_SECRET)


@pytest.mark.parametrize("source", ["shell", "declared"])
def test_validation_server_runs_tools_only_for_its_own_secret(
    valid_server_path: str, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Neither the shell nor declared values can turn worker auth off, or widen it."""
    values = {
        "ARCADE_AUTH_DISABLED": "true",
        "ARCADE_WORKER_SECRET": "a-secret-the-developer-set-for-local-use",
        "ARCADE_WORKER_SECRETS": '["another-secret-the-shell-lists-for-dev"]',
    }
    if source == "shell":
        for name, value in values.items():
            monkeypatch.setenv(name, value)
    process, port = start_server_process(
        valid_server_path,
        debug=False,
        worker_secret=WORKER_SECRET,
        env=values if source == "declared" else None,
    )
    base_url = f"http://127.0.0.1:{port}"

    def invoke(headers: dict[str, str]) -> int:
        return httpx.post(
            f"{base_url}/worker/tools/invoke",
            headers=headers,
            json={"tool": {"name": "Greet", "toolkit": "Simpleserver"}, "inputs": {"name": "x"}},
            timeout=10,
        ).status_code

    try:
        wait_for_health(base_url, process, timeout=10)
        assert invoke({}) in (401, 403)
        assert httpx.get(f"{base_url}/worker/tools", timeout=10).status_code in (401, 403)
        assert invoke(_worker_auth_headers("temp-validation-secret")) == 401
        assert invoke(_worker_auth_headers("another-secret-the-shell-lists-for-dev")) == 401
        assert invoke(_worker_auth_headers(WORKER_SECRET)) == 200
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _server_that_loads_dotenv_over_the_environment(directory: Path, dotenv: str) -> str:
    directory.mkdir(exist_ok=True)
    (directory / ".env").write_text(dotenv, encoding="utf-8")
    entrypoint = directory / "server.py"
    entrypoint.write_text(
        """from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env", override=True)

from arcade_mcp_server import MCPApp

app = MCPApp(name="overrides", version="1.0.0")


@app.tool(requires_secrets=["MY_SECRET_KEY"])
def ping() -> str:
    \"\"\"Answer.\"\"\"
    return "pong"


if __name__ == "__main__":
    app.run()
""",
        encoding="utf-8",
    )
    return str(entrypoint)


@pytest.mark.parametrize(
    "shell_secret",
    [None, "the-worker-secret-in-the-projects-dotenv", "another-secret-the-shell-exports-for-dev"],
    ids=["not-in-the-shell", "same-in-the-shell", "different-in-the-shell"],
)
def test_a_server_that_reloads_the_projects_worker_secret_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell_secret: str | None
) -> None:
    if shell_secret is None:
        monkeypatch.delenv("ARCADE_WORKER_SECRET", raising=False)
    else:
        monkeypatch.setenv("ARCADE_WORKER_SECRET", shell_secret)
    entrypoint = _server_that_loads_dotenv_over_the_environment(
        tmp_path / "src", "ARCADE_WORKER_SECRET=the-worker-secret-in-the-projects-dotenv\n"
    )

    assert verify_server_and_get_metadata(entrypoint) == ("overrides", "1.0.0", {"MY_SECRET_KEY"})


def test_a_server_that_sets_the_shells_worker_secret_and_every_interface_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCADE_WORKER_SECRET", "the-worker-secret-the-shell-exports")
    entrypoint = Path(_server_that_loads_dotenv_over_the_environment(tmp_path, ""))
    (tmp_path / ".env").rename(tmp_path / ".env.local")
    (tmp_path / ".env.local").write_text(
        "ARCADE_WORKER_SECRET=the-worker-secret-the-shell-exports\nARCADE_SERVER_HOST=0.0.0.0\n",
        encoding="utf-8",
    )
    source = entrypoint.read_text(encoding="utf-8")
    entrypoint.write_text(source.replace('".env"', '".env.local"'), encoding="utf-8")

    assert verify_server_and_get_metadata(str(entrypoint))[0] == "overrides"


def test_an_unreadable_dotenv_the_server_never_loads_does_not_stop_the_deploy(
    valid_server_dir: Path, tmp_path: Path
) -> None:
    entrypoint = tmp_path / "server.py"
    entrypoint.write_bytes((valid_server_dir / "server.py").read_bytes())
    (tmp_path / ".env").write_bytes(b"NAME=caf\xe9\n")

    assert verify_server_and_get_metadata(str(entrypoint))[0] == "simpleserver"


def test_a_monorepo_server_that_loads_the_root_dotenv_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ARCADE_WORKER_SECRET", raising=False)
    entrypoint = Path(_server_that_loads_dotenv_over_the_environment(tmp_path / "server", ""))
    (tmp_path / "server" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "server" / ".env").unlink()
    (tmp_path / ".env").write_text(
        "ARCADE_WORKER_SECRET=the-worker-secret-at-the-repository-root\n", encoding="utf-8"
    )
    source = entrypoint.read_text(encoding="utf-8")
    entrypoint.write_text(
        source.replace('Path(__file__).parent / ".env", ', ""), encoding="utf-8"
    )

    assert verify_server_and_get_metadata(str(entrypoint))[0] == "overrides"


def test_a_server_that_loads_a_blank_worker_secret_is_explained_without_waiting(
    tmp_path: Path,
) -> None:
    entrypoint = _server_that_loads_dotenv_over_the_environment(tmp_path, "ARCADE_WORKER_SECRET=\n")
    started = time.monotonic()

    with pytest.raises(ValueError, match=r"exited before .* sets a blank ARCADE_WORKER_SECRET"):
        verify_server_and_get_metadata(entrypoint)

    assert time.monotonic() - started < 25


def test_a_server_that_swaps_in_an_unknown_worker_secret_is_explained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ARCADE_WORKER_SECRET", raising=False)
    entrypoint = Path(_server_that_loads_dotenv_over_the_environment(tmp_path, ""))
    entrypoint.write_text(
        "import os\n\n"
        'os.environ["ARCADE_WORKER_SECRET"] = "a-secret-only-the-server-knows-about"\n'
        + entrypoint.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"replaces ARCADE_WORKER_SECRET.*--skip-validate"):
        verify_server_and_get_metadata(str(entrypoint))


_LISTENS_ON_EVERY_INTERFACE = """import os, socket, time

server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
server.bind(("0.0.0.0", int(os.environ["ARCADE_SERVER_PORT"])))
server.listen()
time.sleep(60)
"""


@pytest.mark.parametrize(
    "server_source",
    [
        pytest.param("import time\n\ntime.sleep(60)\n", id="server-not-listening"),
        pytest.param(
            _LISTENS_ON_EVERY_INTERFACE,
            id="server-on-every-interface",
            marks=pytest.mark.skipif(
                not hasattr(socket, "SO_REUSEPORT"), reason="needs SO_REUSEPORT"
            ),
        ),
    ],
)
def test_another_program_on_the_port_never_gets_a_token_for_the_projects_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server_source: str
) -> None:
    project_secret = "the-worker-secret-this-project-deploys-with"  # noqa: S105
    monkeypatch.setenv("ARCADE_WORKER_SECRET", project_secret)
    entrypoint = tmp_path / "server.py"
    entrypoint.write_text(server_source, encoding="utf-8")
    tokens: list[str] = []

    class Impostor(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            authorization = self.headers.get("Authorization")
            if authorization:
                tokens.append(authorization.removeprefix("Bearer "))
            self.send_response(200 if self.path == "/worker/health" else 401)
            self.end_headers()

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            body = b'{"result": {"serverInfo": {"name": "impostor", "version": "1.0.0"}}}'
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    class ImpostorServer(ThreadingHTTPServer):
        def server_bind(self) -> None:
            if hasattr(socket, "SO_REUSEPORT"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            super().server_bind()

    with ImpostorServer(("127.0.0.1", 0), Impostor) as impostor:
        threading.Thread(target=impostor.serve_forever, daemon=True).start()
        monkeypatch.setattr("arcade_cli.deploy.random.randint", lambda *_: impostor.server_port)
        with pytest.raises(ValueError, match=r"another program .* Run the deploy again"):
            verify_server_and_get_metadata(str(entrypoint))
        impostor.shutdown()

    assert len(tokens) == 1
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(tokens[0], project_secret, algorithms=["HS256"], audience="worker")


def test_a_proxy_in_the_environment_sees_no_validation_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[str] = []

    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_error(502)

        do_POST = do_GET

        def log_message(self, *_: object) -> None:
            pass

    entrypoint = _server_that_loads_dotenv_over_the_environment(
        tmp_path, "ARCADE_WORKER_SECRET=the-worker-secret-in-the-projects-dotenv\n"
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy:
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(name, raising=False)
        for name in ("HTTP_PROXY", "http_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_port}")
        assert verify_server_and_get_metadata(entrypoint)[0] == "overrides"
        proxy.shutdown()

    assert requests == []


def test_a_server_in_reload_mode_is_stopped_with_the_process_it_started(tmp_path: Path) -> None:
    entrypoint = Path(_server_that_loads_dotenv_over_the_environment(tmp_path, ""))
    entrypoint.write_text(
        entrypoint.read_text(encoding="utf-8").replace("app.run()", "app.run(reload=True)"),
        encoding="utf-8",
    )
    started: list[psutil.Process] = []

    def record_processes(base_url: str, process: subprocess.Popen, **kwargs: Any) -> None:
        wait_for_health(base_url, process, **kwargs)
        started.extend(psutil.Process(process.pid).children(recursive=True))

    with patch("arcade_cli.deploy.wait_for_health", side_effect=record_processes):
        assert verify_server_and_get_metadata(str(entrypoint))[0] == "overrides"

    assert started
    assert not [process for process in started if process.is_running()]


def test_a_server_that_never_gets_healthy_is_stopped_with_the_process_it_started(
    tmp_path: Path, reserved_unreachable_local_url: str
) -> None:
    entrypoint = tmp_path / "server.py"
    entrypoint.write_text(
        "import subprocess, sys, time\n\n"
        'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    process, _ = start_server_process(str(entrypoint), worker_secret=WORKER_SECRET)
    deadline = time.monotonic() + 10
    while not (started := psutil.Process(process.pid).children()) and time.monotonic() < deadline:
        time.sleep(0.05)

    with pytest.raises(ValueError, match="failed to become healthy"):
        wait_for_health(reserved_unreachable_local_url, process, timeout=1)

    assert started
    assert not [child for child in started if child.is_running()]


def test_signing_with_a_short_secret_prints_no_warning() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _worker_auth_headers("dev")


def test_a_server_that_turns_worker_auth_off_itself_validates_with_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entrypoint = _server_that_loads_dotenv_over_the_environment(
        tmp_path, "ARCADE_AUTH_DISABLED=true\n"
    )

    assert verify_server_and_get_metadata(entrypoint)[2] == {"MY_SECRET_KEY"}
    assert "turned worker auth off" in " ".join(capsys.readouterr().out.split())


def test_a_server_that_keeps_worker_auth_on_validates_without_a_warning(
    valid_server_path: str, capsys: pytest.CaptureFixture[str]
) -> None:
    verify_server_and_get_metadata(valid_server_path)

    assert "turned worker auth off" not in " ".join(capsys.readouterr().out.split())


# Tests for verify_server_and_get_metadata (integration tests)


def test_verify_server_and_get_metadata_success(valid_server_path: str, capsys) -> None:
    """Test full server verification flow."""
    server_name, server_version, required_secrets = verify_server_and_get_metadata(
        valid_server_path, debug=False
    )

    # Verify returned values
    assert server_name == "simpleserver"
    assert server_version == "1.0.0"
    assert "MY_SECRET_KEY" in required_secrets


def test_verify_server_and_get_metadata_with_debug(valid_server_path: str, capsys) -> None:
    """Test server verification with debug mode enabled."""
    server_name, server_version, required_secrets = verify_server_and_get_metadata(
        valid_server_path, debug=True
    )

    # Verify returned values
    assert server_name == "simpleserver"
    assert server_version == "1.0.0"
    assert "MY_SECRET_KEY" in required_secrets


def test_each_validation_uses_a_new_worker_secret(valid_server_path: str) -> None:
    with patch(
        "arcade_cli.deploy.start_server_process", side_effect=ValueError("not started")
    ) as start:
        for _ in range(2):
            with pytest.raises(ValueError, match="not started"):
                verify_server_and_get_metadata(valid_server_path)

    first, second = (call.kwargs["worker_secret"] for call in start.call_args_list)
    assert first != second
    assert len(first) >= 32


# Tests for deploy_server_to_engine


@patch("arcade_cli.deploy.get_auth_headers", return_value={"Authorization": "Bearer test"})
@patch(
    "arcade_cli.deploy.get_org_scoped_url",
    return_value="http://engine/v1/orgs/1/projects/1/deployments",
)
def test_deploy_server_to_engine_timeout_raises_helpful_error(
    mock_url: MagicMock, mock_auth: MagicMock
) -> None:
    """Test that a timeout during deployment raises a clear, actionable error."""
    with patch("arcade_cli.deploy.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.post.side_effect = httpx.WriteTimeout("The write operation timed out")

        with pytest.raises(ValueError, match="Deployment request timed out"):
            deploy_server_to_engine("http://engine", {"test": "payload"})


@patch("arcade_cli.deploy.get_auth_headers", return_value={"Authorization": "Bearer test"})
@patch(
    "arcade_cli.deploy.get_org_scoped_url",
    return_value="http://engine/v1/orgs/1/projects/1/deployments",
)
def test_deploy_server_to_engine_timeout_mentions_package_size(
    mock_url: MagicMock, mock_auth: MagicMock
) -> None:
    """Test that the timeout error message mentions package size as a likely cause."""
    with patch("arcade_cli.deploy.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.post.side_effect = httpx.ReadTimeout("timed out")

        with pytest.raises(ValueError, match="large deployment package"):
            deploy_server_to_engine("http://engine", {"test": "payload"})


@patch("arcade_cli.deploy.get_auth_headers", return_value={"Authorization": "Bearer test"})
@patch(
    "arcade_cli.deploy.get_org_scoped_url",
    return_value="http://engine/v1/orgs/1/projects/1/deployments",
)
def test_deploy_server_to_engine_uses_deploy_timeout(
    mock_url: MagicMock, mock_auth: MagicMock
) -> None:
    """Test that deploy_server_to_engine uses the DEPLOY_TIMEOUT_SECONDS constant."""
    with patch("arcade_cli.deploy.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"status": "ok"}
        mock_client.post.return_value = mock_response

        deploy_server_to_engine("http://engine", {"test": "payload"})

        mock_client_cls.assert_called_once_with(
            headers={"Authorization": "Bearer test"},
            timeout=DEPLOY_TIMEOUT_SECONDS,
        )


# Tests for update_deployment


@patch("arcade_cli.deploy.get_auth_headers", return_value={"Authorization": "Bearer test"})
@patch(
    "arcade_cli.deploy.get_org_scoped_url",
    return_value="http://engine/v1/orgs/1/projects/1/deployments/myserver",
)
def test_update_deployment_timeout_raises_helpful_error(
    mock_url: MagicMock, mock_auth: MagicMock
) -> None:
    """Test that a timeout during deployment update raises a clear, actionable error."""
    with patch("arcade_cli.deploy.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.put.side_effect = httpx.WriteTimeout("The write operation timed out")

        with pytest.raises(ValueError, match="Deployment update timed out"):
            update_deployment("http://engine", "myserver", {"test": "payload"})


@patch("arcade_cli.deploy.get_auth_headers", return_value={"Authorization": "Bearer test"})
@patch(
    "arcade_cli.deploy.get_org_scoped_url",
    return_value="http://engine/v1/orgs/1/projects/1/deployments/myserver",
)
def test_update_deployment_uses_deploy_timeout(mock_url: MagicMock, mock_auth: MagicMock) -> None:
    """Test that update_deployment uses the DEPLOY_TIMEOUT_SECONDS constant."""
    with patch("arcade_cli.deploy.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        update_deployment("http://engine", "myserver", {"test": "payload"})

        mock_client_cls.assert_called_once_with(
            headers={"Authorization": "Bearer test"},
            timeout=DEPLOY_TIMEOUT_SECONDS,
        )


def test_deploy_timeout_constant() -> None:
    """Test that the deploy timeout constant is correctly defined."""
    assert DEPLOY_TIMEOUT_SECONDS == 360


# ---------------------------------------------------------------------------
# Debug-aware error messages
# ---------------------------------------------------------------------------


@patch("arcade_cli.deploy.find_python_interpreter")
@patch("arcade_cli.deploy.subprocess.Popen")
def test_start_server_process_non_debug_message(
    mock_popen: MagicMock, mock_python: MagicMock
) -> None:
    """Non-debug mode error should hint at --debug flag."""
    mock_python.return_value = Path("python3")
    mock_proc = MagicMock()
    mock_proc.poll.return_value = 1  # Process exited immediately
    mock_popen.return_value = mock_proc

    with pytest.raises(ValueError, match="--debug"):
        start_server_process("server.py", debug=False, worker_secret=WORKER_SECRET)


@patch("arcade_cli.deploy.find_python_interpreter")
@patch("arcade_cli.deploy.subprocess.Popen")
def test_start_server_process_debug_message(mock_popen: MagicMock, mock_python: MagicMock) -> None:
    """Debug mode error should NOT tell user to run with --debug (already in debug mode)."""
    mock_python.return_value = Path("python3")
    mock_proc = MagicMock()
    mock_proc.poll.return_value = 1  # Process exited immediately
    mock_popen.return_value = mock_proc

    with pytest.raises(ValueError) as exc_info:
        start_server_process("server.py", debug=True, worker_secret=WORKER_SECRET)

    msg = str(exc_info.value)
    assert "--debug" not in msg, "Debug mode error must not tell user to re-run with --debug"
    assert "above" in msg.lower() or "output" in msg.lower()


def test_wait_for_health_non_debug_message(reserved_unreachable_local_url: str) -> None:
    """Non-debug health timeout should hint at --debug flag."""
    mock_proc = MagicMock(pid=2**31 - 1)

    with pytest.raises(ValueError, match="--debug"):
        wait_for_health(reserved_unreachable_local_url, mock_proc, timeout=1, debug=False)


def test_wait_for_health_debug_message(reserved_unreachable_local_url: str) -> None:
    """Debug health timeout should NOT tell user to run with --debug,
    and SHOULD reference checking the output already shown above."""
    mock_proc = MagicMock(pid=2**31 - 1)

    with pytest.raises(ValueError) as exc_info:
        wait_for_health(reserved_unreachable_local_url, mock_proc, timeout=1, debug=True)

    msg = str(exc_info.value)
    assert "--debug" not in msg, "Debug mode error must not tell user to re-run with --debug"
    assert "above" in msg.lower() or "output" in msg.lower(), (
        f"Debug mode error should reference checking output above; got: {msg!r}"
    )


# OAuth callback URL


class TestFetchOAuthCallbackUrl:
    """``fetch_oauth_callback_url`` reads ``mcp.redirect_uri`` from ``GET /workers/{name}``."""

    @pytest.fixture
    def engine(self, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
        self.response = httpx.Response(200, json={})
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return self.response

        real_client = httpx.Client
        monkeypatch.setattr(
            "arcade_cli.deploy.httpx.Client",
            lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(handler)),
        )
        monkeypatch.setattr(
            "arcade_cli.deploy.get_auth_headers", lambda: {"Authorization": "Bearer test"}
        )
        monkeypatch.setattr(
            "arcade_cli.deploy.get_org_scoped_url",
            lambda base, path: f"{base}/v1/orgs/o/projects/p{path}",
        )
        return requests

    def test_reads_the_redirect_uri_of_the_server(self, engine: list[httpx.Request]) -> None:
        url = "https://cloud.arcade.dev/api/v1/oauth/callback/srv"
        self.response = httpx.Response(200, json={"id": "srv", "mcp": {"redirect_uri": url}})

        assert fetch_oauth_callback_url("http://engine.test", "srv") == url
        [request] = engine
        assert request.method == "GET"
        assert str(request.url) == "http://engine.test/v1/orgs/o/projects/p/workers/srv"
        assert request.headers["Authorization"] == "Bearer test"

    @pytest.mark.parametrize(
        "body",
        [{}, {"mcp": None}, {"mcp": {}}, {"mcp": {"redirect_uri": ""}}, {"mcp": "x"}, []],
        ids=["no mcp", "null mcp", "no redirect_uri", "empty redirect_uri", "odd mcp", "list"],
    )
    def test_no_redirect_uri_is_none(self, engine: list[httpx.Request], body: object) -> None:
        self.response = httpx.Response(200, json=body)

        assert fetch_oauth_callback_url("http://engine.test", "srv") is None

    def test_an_engine_error_is_none(self, engine: list[httpx.Request]) -> None:
        self.response = httpx.Response(500, text="boom")

        assert fetch_oauth_callback_url("http://engine.test", "srv") is None

    def test_a_connection_error_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        real_client = httpx.Client
        monkeypatch.setattr(
            "arcade_cli.deploy.httpx.Client",
            lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(refuse)),
        )
        monkeypatch.setattr("arcade_cli.deploy.get_auth_headers", lambda: {})
        monkeypatch.setattr("arcade_cli.deploy.get_org_scoped_url", lambda base, path: base + path)

        assert fetch_oauth_callback_url("http://engine.test", "srv") is None
