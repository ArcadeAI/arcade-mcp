"""Running a start command locally and finding its MCP endpoint.

The servers here are stand-ins from ``start_command_servers/fakes`` so these tests need no
network; ``test_start_command_matrix.py`` runs the real frameworks.
"""

import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import psutil
import pytest
from arcade_cli.start_command import (
    StartCommand,
    StartCommandError,
    TokenRequiredError,
    _expand_variables,
    fetch_well_known,
    list_tools,
    resolve_start_command,
    run_locally,
)

FAKES = Path(__file__).parent / "start_command_servers" / "fakes"

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no /bin/sh")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def distinct_free_ports(count: int) -> set[int]:
    ports: set[int] = set()
    while len(ports) < count:
        ports.add(free_port())
    return ports


@pytest.fixture
def project(tmp_path: Path) -> Path:
    for fake in FAKES.glob("*.py"):
        shutil.copy(fake, tmp_path / fake.name)
    return tmp_path


@pytest.fixture
def unrelated_mcp_server(project: Path) -> Iterator[int]:
    """An MCP server on this machine that the start command did not start."""
    port = free_port()
    process = subprocess.Popen(
        [sys.executable, str(project / "fake_mcp.py"), "--port", str(port)], cwd=project
    )
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                break
            except OSError:
                time.sleep(0.05)
        yield port
    finally:
        process.kill()
        process.wait()


def test_an_sdk_style_server_on_a_non_default_port_is_found(project: Path) -> None:
    port = free_port()
    start = resolve_start_command(project, command=f"python fake_mcp.py --port {port}")

    with run_locally(start, project) as endpoint:
        assert endpoint.port == port
        assert endpoint.path == "/mcp"
        assert endpoint.url == f"http://127.0.0.1:{port}/mcp"
        assert endpoint.handshake.server_name == "fake-mcp"
        assert [tool["name"] for tool in list_tools(endpoint)] == ["echo"]


def test_a_server_on_the_root_path_is_found(project: Path) -> None:
    start = resolve_start_command(
        project, command=f"python fake_mcp.py --port {free_port()} --path /"
    )

    with run_locally(start, project) as endpoint:
        assert endpoint.path == "/"


def test_a_server_mounted_elsewhere_needs_path(project: Path) -> None:
    command = f"python fake_mcp.py --port {free_port()} --path /api/mcp"

    with (
        pytest.raises(StartCommandError, match="answered the MCP handshake on no path"),
        run_locally(resolve_start_command(project, command=command), project, timeout=3),
    ):
        pass

    with run_locally(
        resolve_start_command(project, command=command, path="/api/mcp"), project
    ) as endpoint:
        assert endpoint.path == "/api/mcp"


def test_a_listener_in_a_descendant_process_is_found(project: Path) -> None:
    port = free_port()
    start = resolve_start_command(
        project, command=f"python fake_mcp.py --launcher --port {port}"
    )

    with run_locally(start, project) as endpoint:
        assert endpoint.port == port
        launcher = psutil.Process(endpoint.pid)
        children = launcher.children(recursive=True)
        assert children
        assert not any(conn.status == psutil.CONN_LISTEN for conn in launcher.net_connections())

    assert not any(child.is_running() for child in children)


def test_uvicorn_workers_are_found(project: Path) -> None:
    port = free_port()
    start = resolve_start_command(
        project, command=f"uvicorn asgi_app:app --port {port} --workers 2"
    )

    with run_locally(start, project, timeout=60) as endpoint:
        assert endpoint.port == port
        assert [tool["name"] for tool in list_tools(endpoint)] == ["echo"]


def test_an_event_stream_response_is_read(project: Path) -> None:
    start = resolve_start_command(project, command=f"python fake_mcp.py --port {free_port()} --sse")

    with run_locally(start, project) as endpoint:
        assert endpoint.handshake.session_id == "fake-session"
        assert [tool["name"] for tool in list_tools(endpoint)] == ["echo"]


def test_every_page_of_tools_is_listed(project: Path) -> None:
    start = resolve_start_command(
        project, command=f"python fake_mcp.py --port {free_port()} --tools one,two,three"
    )

    with run_locally(start, project) as endpoint:
        assert [tool["name"] for tool in list_tools(endpoint)] == ["one", "two", "three"]


def test_a_failed_tools_list_is_reported(project: Path) -> None:
    start = resolve_start_command(
        project, command=f"python fake_mcp.py --port {free_port()} --fail-tools-list"
    )

    with (
        run_locally(start, project) as endpoint,
        pytest.raises(StartCommandError, match="tools/list failed.*tools are unavailable"),
    ):
        list_tools(endpoint)


def test_a_web_page_is_not_an_mcp_endpoint(project: Path) -> None:
    # / and /mcp answer 200 with HTML; the MCP endpoint is elsewhere.
    command = f"python fake_mcp.py --port {free_port()} --path /api/mcp --html-elsewhere"

    with (
        pytest.raises(StartCommandError, match="answered the MCP handshake on no path"),
        run_locally(resolve_start_command(project, command=command), project, timeout=3),
    ):
        pass


def test_a_command_that_isnt_installed_is_reported(project: Path) -> None:
    start = resolve_start_command(project, command="no-such-server-command --port 8000")

    with (
        pytest.raises(StartCommandError, match="`no-such-server-command` wasn't found"),
        run_locally(start, project),
    ):
        pass


@posix_only
def test_a_missing_program_later_in_the_command_is_reported(project: Path) -> None:
    start = resolve_start_command(project, command="cd . && no-such-server-command --port $PORT")

    with (
        pytest.raises(StartCommandError, match="a program it runs wasn't found"),
        run_locally(start, project),
    ):
        pass


@pytest.mark.parametrize("port", ["$PORT", "${PORT}", '"$PORT"'])
def test_the_port_hint_is_filled_in(project: Path, port: str) -> None:
    start = resolve_start_command(project, command=f"python fake_mcp.py --port {port}")

    with run_locally(start, project) as endpoint:
        assert endpoint.handshake is not None


@pytest.mark.parametrize("port", ["$PORT", "${PORT}", '"$PORT"'])
def test_the_port_hint_is_filled_in_without_a_shell(
    project: Path, port: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("arcade_cli.start_command._RUNNER_SHELL", None)
    start = resolve_start_command(project, command=f"python fake_mcp.py --port {port}")

    with run_locally(start, project) as endpoint:
        assert endpoint.handshake is not None


def test_without_a_shell_values_stay_one_argument_and_unset_names_are_empty() -> None:
    argv = ["serve", "$DIR", "--name=${NAME}!", "$UNSET", "$", "100%"]

    assert _expand_variables(argv, {"DIR": r"C:\My Files", "NAME": "a"}) == [
        "serve",
        r"C:\My Files",
        "--name=a!",
        "",
        "$",
        "100%",
    ]


@posix_only
def test_the_command_is_read_by_a_shell_and_the_server_under_it_is_stopped(project: Path) -> None:
    # The trailing `; true` keeps the shell running as the server's parent.
    command = "cd . && python fake_mcp.py --port ${PORT:-1}; true"
    start = resolve_start_command(project, command=command)

    with run_locally(start, project) as endpoint:
        servers = psutil.Process(endpoint.pid).children(recursive=True)
        assert servers

    assert not any(server.is_running() for server in servers)


@posix_only
def test_a_single_quoted_variable_is_not_filled_in(project: Path) -> None:
    start = resolve_start_command(project, command="python fake_mcp.py --port '$PORT'")

    with pytest.raises(StartCommandError, match="exited with code 2"), run_locally(start, project):
        pass


@posix_only
def test_a_background_process_is_stopped_when_the_command_has_exited(project: Path) -> None:
    command = "sleep 60 & echo $! > background.pid; exit 3"
    start = resolve_start_command(project, command=command)

    with pytest.raises(StartCommandError, match="exited with code 3"), run_locally(start, project):
        pass

    pid = int((project / "background.pid").read_text())
    # A stopped orphan can stay a zombie where nothing reaps it, as in some containers.
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE


def test_a_listener_that_is_not_loopback_is_refused(project: Path) -> None:
    port = free_port()
    start = resolve_start_command(
        project, command=f"python fake_mcp.py --port {port} --host 0.0.0.0"
    )

    with pytest.raises(StartCommandError, match=rf"0\.0\.0\.0:{port}"), run_locally(start, project):
        pass


def test_the_listener_that_answers_the_handshake_wins(project: Path) -> None:
    # Owned ports are probed in ascending order, so the decoy is tried first.
    decoy, port = sorted(distinct_free_ports(2))
    start = resolve_start_command(
        project, command=f"python fake_mcp.py --port {port} --decoy-port {decoy}"
    )

    with run_locally(start, project) as endpoint:
        assert endpoint.port == port


@pytest.mark.skipif(not socket.has_ipv6, reason="needs IPv6 loopback")
def test_a_listener_on_ipv6_loopback_only_is_refused(project: Path) -> None:
    port = free_port()
    start = resolve_start_command(project, command=f"python fake_mcp.py --port {port} --host ::1")

    with (
        pytest.raises(StartCommandError, match=rf"\[::1\]:{port}.*127\.0\.0\.1"),
        run_locally(start, project, timeout=3),
    ):
        pass


def test_a_listener_outside_the_process_tree_is_ignored(
    project: Path, unrelated_mcp_server: int
) -> None:
    sleeper = "python -c \"import time; time.sleep(30)\""

    with (
        pytest.raises(StartCommandError, match="listened on no loopback port"),
        run_locally(resolve_start_command(project, command=sleeper), project, timeout=3),
    ):
        pass


def test_a_server_that_exits_is_reported(project: Path) -> None:
    start = resolve_start_command(project, command='python -c "raise SystemExit(3)"')

    with pytest.raises(StartCommandError, match="exited with code 3"), run_locally(start, project):
        pass


def test_an_endpoint_that_needs_a_token_is_found_and_listing_says_so(project: Path) -> None:
    start = resolve_start_command(
        project, command=f"python fake_mcp.py --port {free_port()} --bearer secret"
    )

    with run_locally(start, project) as endpoint:
        assert endpoint.path == "/mcp"
        assert endpoint.handshake is None
        assert endpoint.token_challenge is not None
        assert endpoint.token_challenge.startswith("Bearer")
        with pytest.raises(TokenRequiredError):
            list_tools(endpoint)


def test_a_server_that_needs_a_token_only_to_list_tools_says_so(project: Path) -> None:
    start = resolve_start_command(
        project, command=f"python fake_mcp.py --port {free_port()} --bearer-for-tools secret"
    )

    with run_locally(start, project) as endpoint:
        assert endpoint.handshake is not None
        with pytest.raises(TokenRequiredError):
            list_tools(endpoint)


def test_headers_reach_the_handshake_and_the_listing(project: Path) -> None:
    command = f"python fake_mcp.py --port {free_port()} --key-header X-API-Key --key k1"
    start = resolve_start_command(project, command=command)

    with run_locally(start, project, headers={"X-API-Key": "k1"}) as endpoint:
        assert endpoint.handshake is not None
        assert [tool["name"] for tool in list_tools(endpoint, headers={"X-API-Key": "k1"})] == [
            "echo"
        ]


def test_a_refused_key_is_reported_as_needing_a_token(project: Path) -> None:
    command = f"python fake_mcp.py --port {free_port()} --key-header X-API-Key --key k1"
    start = resolve_start_command(project, command=command)

    with run_locally(start, project, headers={"X-API-Key": "wrong"}) as endpoint:
        assert endpoint.handshake is None
        assert endpoint.token_challenge == ""


def test_well_known_documents_are_read_from_the_root_and_under_the_path(project: Path) -> None:
    command = (
        f"python fake_mcp.py --port {free_port()} "
        """--well-known 'oauth-authorization-server={"issuer": "https://auth.example"}'"""
    )
    start = resolve_start_command(project, command=command)

    with run_locally(start, project) as endpoint:
        assert fetch_well_known(endpoint, "oauth-authorization-server") == {
            "issuer": "https://auth.example"
        }
        assert fetch_well_known(endpoint, "oauth-protected-resource") is None


class _RecordingHandler(BaseHTTPRequestHandler):
    received: list[dict[str, str]]

    def do_POST(self) -> None:
        self.received.append(dict(self.headers))
        self.send_response(401)
        self.end_headers()

    do_GET = do_POST

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def foreign_listener() -> Iterator[tuple[int, list[dict[str, str]]]]:
    """A listener on this machine, outside the start command's process tree, that records
    the headers of every request it gets."""
    received: list[dict[str, str]] = []
    handler = type("Handler", (_RecordingHandler,), {"received": received})
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], received
    finally:
        server.shutdown()
        server.server_close()


def test_a_fixed_port_held_by_another_process_gets_no_probe(
    project: Path,
    foreign_listener: tuple[int, list[dict[str, str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another process binds the port picked for the server before the server does.
    port, received = foreign_listener
    monkeypatch.setattr("arcade_cli.start_command._free_port", lambda: port)
    start = StartCommand(
        command='python -c "import time; time.sleep(30)" --port 8000',
        source="fastmcp",
        port=8000,
        path="/mcp",
    )

    with (
        pytest.raises(StartCommandError, match="listened on no loopback port"),
        run_locally(start, project, timeout=3, headers={"X-API-Key": "secret"}),
    ):
        pass

    assert received == []


def test_a_fixed_port_is_found_once_the_server_holds_it(project: Path) -> None:
    start = StartCommand(
        command="python fake_mcp.py --port 8000 --key-header X-API-Key --key k1",
        source="fastmcp",
        port=8000,
        path="/mcp",
    )

    with run_locally(start, project, headers={"X-API-Key": "k1"}) as endpoint:
        assert endpoint.handshake is not None
        assert endpoint.handshake.server_name == "fake-mcp"
