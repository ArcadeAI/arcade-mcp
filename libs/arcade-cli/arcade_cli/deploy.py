import asyncio
import base64
import io
import logging
import os
import random
import subprocess
import sys
import tarfile
import time
import warnings
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from secrets import token_urlsafe
from typing import Any, TypedDict, cast

import httpx
import jwt
from arcade_core.subprocess_utils import get_windows_no_window_creationflags
from arcade_mcp_server.settings import find_env_file
from dotenv import dotenv_values, load_dotenv
from pydantic import BaseModel, Field
from rich.columns import Columns
from rich.console import Group
from rich.live import Live
from rich.prompt import Confirm
from rich.spinner import Spinner
from rich.text import Text

from arcade_cli.configure import find_python_interpreter
from arcade_cli.console import console
from arcade_cli.context import (
    DeploymentsRunner,
    DiscoveryError,
    DiscoveryNotFoundError,
    fetch_discovery,
    resolve_active_context,
)
from arcade_cli.deploy_config import RUNNER_SETTINGS_PATH
from arcade_cli.deploy_outcome import print_failure_reason, print_sign_in_needed
from arcade_cli.secret import load_env_file
from arcade_cli.start_command import answers_on_loopback, stop_process_tree
from arcade_cli.utils import (
    exit_if_strong_authentication_required,
    get_auth_headers,
    get_org_scoped_url,
    resolve_engine_base_url,
    secret_url_path,
    validate_and_get_config,
    validate_secret_key,
)

logger = logging.getLogger(__name__)


# Constants

DEPLOY_TIMEOUT_SECONDS = 360

# Models


class MCPClientInfo(BaseModel):
    """MCP client information for initialize request."""

    name: str
    version: str


class MCPInitializeParams(BaseModel):
    """Parameters for MCP initialize request."""

    capabilities: dict = Field(default_factory=dict)
    clientInfo: MCPClientInfo
    protocolVersion: str


class MCPInitializeRequest(BaseModel):
    """MCP initialize request payload."""

    id: int
    jsonrpc: str = "2.0"
    method: str = "initialize"
    params: MCPInitializeParams


class DeployRefusedError(ValueError):
    """The deploy is refused before anything is uploaded; the message names the reason."""


class ToolkitBundle(BaseModel):
    """A toolkit bundle for deployment.

    An Arcade server bundle has ``type`` and ``entrypoint``. An MCP server bundle has
    ``protocol="mcp"`` and the ``command`` the runner starts it with instead.
    """

    name: str
    version: str
    bytes: str
    type: str | None = "mcp"
    entrypoint: str | None = None
    protocol: str | None = None
    command: str | None = None

    @classmethod
    def mcp_server(cls, name: str, version: str, archive: str, command: str) -> "ToolkitBundle":
        """An MCP server bundle: ``archive`` is the base64 tarball, ``command`` starts it."""
        return cls(
            name=name, version=version, bytes=archive, type=None, protocol="mcp", command=command
        )


class DeploymentToolkits(BaseModel):
    """Toolkits section of deployment request."""

    bundles: list[ToolkitBundle]
    packages: list[str] = Field(default_factory=list)


class OAuthClientSettings(BaseModel):
    """A pre-registered OAuth client the Engine signs users in to an MCP server with."""

    client_id: str
    client_secret: str


class CreateDeploymentRequest(BaseModel):
    """Deployment request payload for /v1/deployments endpoint.

    ``environment`` and ``secrets`` are sent when the project has a deploy config;
    ``oauth_client`` only for MCP servers.
    """

    name: str
    description: str
    toolkits: DeploymentToolkits
    provider: str | None = None
    environment: dict[str, str] | None = None
    secrets: dict[str, str] | None = None
    oauth_client: OAuthClientSettings | None = None

    def model_dump(self, **kwargs: Any) -> dict:
        kwargs.setdefault("exclude_none", True)
        return super().model_dump(**kwargs)


class UpdateDeploymentRequest(BaseModel):
    """Deployment request payload for /v1/deployments/{deployment_name} endpoint.

    The Engine stores exactly the ``environment`` and ``secrets`` an update carries, so a
    deploy with a deploy config sends its full declared set. Without ``oauth_client`` the Engine keeps
    the stored client.
    """

    description: str
    toolkits: DeploymentToolkits
    environment: dict[str, str] | None = None
    secrets: dict[str, str] | None = None
    oauth_client: OAuthClientSettings | None = None

    def model_dump(self, **kwargs: Any) -> dict:
        kwargs.setdefault("exclude_none", True)
        return super().model_dump(**kwargs)


# Engine Capabilities


def check_mcp_deployments(engine_url: str) -> list[DeploymentsRunner]:
    """Refuse unless the Engine hosts MCP servers; return its Python runners.

    Read from the Engine's discovery document before anything is uploaded.
    """
    try:
        discovery = fetch_discovery(engine_url)
    except DiscoveryNotFoundError as e:
        raise DeployRefusedError(
            f"The Arcade Engine at {engine_url} predates MCP server deploys, so it can't host "
            "this server. Servers built with arcade-mcp still deploy."
        ) from e
    except DiscoveryError as e:
        raise DeployRefusedError(
            f"Couldn't check whether the Arcade Engine at {engine_url} hosts MCP servers: {e}"
        ) from e

    deployments = discovery.deployments
    if not deployments.enabled:
        reason = deployments.reason or "deployments are not enabled on this installation"
        raise DeployRefusedError(f"This installation is not accepting deployments: {reason}.")
    if "mcp" not in deployments.protocols:
        raise DeployRefusedError(
            "This Arcade installation doesn't host MCP servers yet: its Engine deploys only "
            "servers built with arcade-mcp. Ask your administrator to upgrade it."
        )
    return [runner for runner in deployments.runners if runner.language == "python"]


def deployment_runners(engine_url: str) -> list[DeploymentsRunner]:
    """The Engine's Python runners, from its discovery document; none when it can't say.

    For Arcade servers, which every Engine hosts: an Engine without discovery, or without
    runners in it, still takes the deploy, just without the checks that need a runner.
    """
    try:
        discovery = fetch_discovery(engine_url)
    except DiscoveryError:
        return []
    return [r for r in discovery.deployments.runners if r.language == "python"]


# Deployment Status Functions


class DeploymentStatus(TypedDict):
    """What the Engine reports about a deployment."""

    # "pending", "updating", "unknown", "running", "failed" or "degraded".
    status: str
    # Why the release failed or is degraded; empty from an Engine that doesn't say.
    error: str
    # Whether a running server lists no tools until someone signs in to it.
    authorization_required: bool


def _update_rollout_left_pending(status: str) -> bool:
    return status in {"updating", "failed", "degraded"}


def _get_deployment_status(engine_url: str, server_name: str) -> DeploymentStatus:
    """
    Get the status of a deployment.

    Args:
        engine_url: The base URL of the Arcade Engine
        server_name: The name of the server to get the status of

    Returns:
        The status of the deployment. An older Engine may omit any field but ``status``.
    """
    url = get_org_scoped_url(engine_url, f"/deployments/{server_name}/status")
    client = httpx.Client(headers=get_auth_headers(), timeout=DEPLOY_TIMEOUT_SECONDS)
    response = client.get(url)
    response.raise_for_status()
    body = response.json()
    error = body.get("error")
    return DeploymentStatus(
        status=cast(str, body.get("status", "unknown")),
        error=error if isinstance(error, str) else "",
        authorization_required=body.get("authorization_required") is True,
    )


async def _poll_deployment_status(
    engine_url: str,
    server_name: str,
    state: DeploymentStatus,
    debug: bool = False,
) -> None:
    """Poll deployment status until it's running or error."""
    while state["status"] in ["pending", "unknown", "updating"]:
        try:
            state.update(_get_deployment_status(engine_url, server_name))
            if state["status"] in ["running", "failed", "degraded"]:
                break
        except Exception as e:
            if debug:
                console.print(f"Error polling status: {e}", style="dim red")
        await asyncio.sleep(5)


async def _stream_deployment_logs_to_deque(
    engine_url: str,
    server_name: str,
    log_deque: deque,
    state: DeploymentStatus,
    debug: bool = False,
) -> None:
    """Stream deployment logs into a deque with retry logic."""
    stream_url = get_org_scoped_url(engine_url, f"/deployments/{server_name}/logs/stream")

    while state["status"] in ["pending", "unknown", "updating"]:
        try:
            auth_headers = get_auth_headers()
            async with (
                httpx.AsyncClient(timeout=None) as client,  # noqa: S113 - expected indefinite log stream
                client.stream("GET", stream_url, headers=auth_headers) as response,
            ):
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if line.strip():
                        log_deque.append(line)
                    # End state check
                    if state["status"] not in ["pending", "unknown", "updating"]:
                        break
        except httpx.HTTPStatusError as e:
            # 500s are expected during the deployment warm-up period
            if debug and e.response.status_code != 500:
                console.print(f"Failed to stream logs: {e.response.status_code}", style="dim red")
            await asyncio.sleep(3)
        except Exception as e:
            if debug:
                console.print(f"Error streaming logs: {e}", style="dim red")
            await asyncio.sleep(3)


async def _monitor_deployment_with_logs(
    engine_url: str,
    server_name: str,
    debug: bool = False,
    is_update: bool = False,
) -> tuple[DeploymentStatus, list[str]]:
    """
    Monitor deployment with live status and streaming logs display.

    Args:
        engine_url: The base URL of the Arcade Engine
        server_name: The name of the server to monitor
        debug: Whether to show debug information
        is_update: If True, wait for status to be 'updating' before streaming logs or 'failed' before exiting

    Returns:
        Tuple of (final deployment status, list of all logs collected)
    """
    state = DeploymentStatus(status="pending", error="", authorization_required=False)
    log_deque: deque[str] = deque(maxlen=1000)

    # Friendly messages that rotate while waiting for logs
    waiting_messages = [
        "Waiting for logs...",
        "Still getting logs ready...",
        "Build environment warming up...",
        "Preparing deployment resources...",
    ]

    status_task = asyncio.create_task(
        _poll_deployment_status(engine_url, server_name, state, debug)
    )

    # Don't stream logs until the deployment is 'updating' or 'failed' otherwise we will get logs from the previous deployment
    if is_update:
        while not _update_rollout_left_pending(state["status"]):
            await asyncio.sleep(1)

    # Start log streaming task
    logs_task = asyncio.create_task(
        _stream_deployment_logs_to_deque(engine_url, server_name, log_deque, state, debug)
    )

    # Live display with spinner and logs
    spinner = Spinner("dots", style="green")
    log_spinner = Spinner("dots", style="dim")

    start_time = time.time()

    with Live(console=console, refresh_per_second=4) as live:
        while state["status"] in ["pending", "unknown", "updating"]:
            elapsed = int(time.time() - start_time)

            # Show different messages based on status
            if state["status"] == "updating":
                status_text = Text(
                    "Updating deployment (this may take a few minutes)...", style="bold green"
                )
            else:
                status_text = Text(
                    "Deployment in progress (this may take a few minutes)...", style="bold green"
                )
            status_line = Columns([spinner, status_text], padding=(0, 1))

            logs_header = Text("\nRecent logs:", style="dim")

            if log_deque:
                # Get the last logs and ensure we only show 6 lines total
                recent_logs = list(log_deque)[-6:]
                log_lines_text = Text()
                for log_line in recent_logs:
                    log_lines_text.append(f"  {log_line}\n", style="dim")
                # Pad with empty lines if we have fewer than 6 logs
                for _ in range(6 - len(recent_logs)):
                    log_lines_text.append("\n")

                footer = Text(
                    "\nYou can safely exit with Ctrl+C at any time. The deployment will continue normally.",
                    style="green",
                )
                display = Group(Text("\n"), status_line, logs_header, log_lines_text, footer)
            else:
                # Rotate message every 7 seconds while waiting for logs
                message_index = (elapsed // 7) % len(waiting_messages)
                current_message = waiting_messages[message_index]
                waiting_line = Columns(
                    [log_spinner, Text(current_message, style="dim italic")], padding=(0, 1)
                )
                padding = Text("\n" * 5)
                footer = Text(
                    "\nYou can safely exit with Ctrl+C at any time. The deployment will continue normally.",
                    style="green",
                )
                display = Group(
                    Text("\n"), status_line, logs_header, Text("  "), waiting_line, padding, footer
                )

            live.update(display)
            await asyncio.sleep(0.25)

    status_task.cancel()
    logs_task.cancel()
    await asyncio.gather(status_task, logs_task, return_exceptions=True)

    all_logs = list(log_deque)

    return state, all_logs


# Create Deployment Functions


def server_already_exists(engine_url: str, server_name: str) -> bool:
    """Check if a server already exists in the Arcade Engine."""
    url = get_org_scoped_url(engine_url, f"/workers/{server_name}")
    client = httpx.Client(headers=get_auth_headers())
    response = client.get(url)
    if response.status_code == 404:
        return False

    response.raise_for_status()

    return cast(bool, response.json().get("managed"))


def fetch_oauth_callback_url(engine_url: str, server_name: str) -> str | None:
    """The OAuth callback URL Arcade gives the server, or None if the Engine has none.

    Read from ``mcp.redirect_uri`` of ``GET /workers/{name}``; the Engine fills it in for a
    server deployed with an ``oauth_client``. The deploy has already succeeded by the time
    this runs, so any failure to read it is None rather than an error.
    """
    url = get_org_scoped_url(engine_url, f"/workers/{server_name}")
    try:
        with httpx.Client(headers=get_auth_headers(), timeout=DEPLOY_TIMEOUT_SECONDS) as client:
            response = client.get(url)
            response.raise_for_status()
            worker = response.json()
    except (httpx.HTTPError, ValueError):
        logger.debug("Couldn't read the OAuth callback URL of %s", server_name, exc_info=True)
        return None
    mcp = worker.get("mcp") if isinstance(worker, dict) else None
    redirect_uri = mcp.get("redirect_uri") if isinstance(mcp, dict) else None
    return redirect_uri if isinstance(redirect_uri, str) and redirect_uri else None


def update_deployment(
    engine_url: str,
    server_name: str,
    update_deployment_request: dict,
    debug: bool = False,
) -> None:
    """Update a deployment in the Arcade Engine.

    Args:
        engine_url: The base URL of the Arcade Engine
        server_name: The name of the server to update
        update_deployment_request: The update deployment request payload
        debug: Whether to show debug information

    Raises:
        httpx.HTTPStatusError: If the deployment request fails
        httpx.ConnectError: If connection to the engine fails
    """
    url = get_org_scoped_url(engine_url, f"/deployments/{server_name}")
    client = httpx.Client(headers=get_auth_headers(), timeout=DEPLOY_TIMEOUT_SECONDS)

    try:
        response = client.put(url, json=update_deployment_request)
        response.raise_for_status()
    except httpx.TimeoutException as e:
        raise ValueError(
            f"Deployment update timed out. This is often caused by a large deployment "
            f"package. Try reducing package size by removing unnecessary files "
            f"(data files, large assets, etc.) from your project directory. "
            f"Current timeout: {DEPLOY_TIMEOUT_SECONDS}s. Details: {e}"
        ) from e
    except httpx.ConnectError as e:
        raise ValueError(f"Failed to connect to Arcade Engine at {engine_url}: {e}") from e
    except httpx.HTTPStatusError as e:
        error_detail = ""
        try:
            error_json = e.response.json()
            error_detail = f": {error_json}"
        except Exception:
            error_detail = f": {e.response.text}"

        raise ValueError(
            f"Deployment update failed with HTTP {e.response.status_code}{error_detail}"
        ) from e
    finally:
        client.close()


def create_package_archive(
    package_dir: Path,
    runner_settings: str | None = None,
    *,
    replaced: Mapping[Path, str] | None = None,
    added: Mapping[str, Path | bytes] | None = None,
) -> str:
    """
    Create a tar.gz archive of the package directory.

    Args:
        package_dir: Path to the package directory to archive
        runner_settings: The contents of ``.arcade/deploy.json``, added to the archive
            when given. The project's own copy, a hidden file, is always left behind.
        replaced: Packed text for project files, by resolved path, in place of their
            contents (bundling strips index config from them).
        added: Files to add, by their path in the project, such as bundled wheels. The
            project's own files under those directories are left behind.

    Returns:
        Base64-encoded string of the tar.gz archive bytes

    Raises:
        ValueError: If package_dir doesn't exist or is not a directory
    """
    if not package_dir.exists():
        raise ValueError(f"Package directory not found: {package_dir}")

    if not package_dir.is_dir():
        raise ValueError(f"Package path must be a directory: {package_dir}")

    def exclude_filter(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
        """Filter for files/directories to exclude from the archive.

        Filters out:
        - Hidden files and directories
        - __pycache__ directories
        - .egg-info directories
        - dist and build directories
        - files ending with .lock
        """
        name = tarinfo.name

        parts = Path(name).parts

        for part in parts:
            if (
                part.startswith(".")
                or part == "__pycache__"
                or part.endswith(".egg-info")
                or part in ["dist", "build"]
                or part.endswith(".lock")
            ):
                return None

        return _without_packed(tarinfo, package_dir.resolve(), replaced, added)

    # Create tar.gz archive in memory
    byte_stream = io.BytesIO()
    with tarfile.open(fileobj=byte_stream, mode="w:gz") as tar:
        tar.add(package_dir, arcname=package_dir.name, filter=exclude_filter)
        if runner_settings is not None:
            _add_runner_settings(tar, package_dir.name, runner_settings)
        _add_packed(tar, package_dir.name, package_dir.resolve(), replaced, added)

    # Get bytes and encode to base64
    byte_stream.seek(0)
    package_bytes = byte_stream.read()
    package_bytes_b64 = base64.b64encode(package_bytes).decode("utf-8")

    return package_bytes_b64


def create_mcp_bundle(
    project_dir: Path,
    runner_settings: str | None = None,
    *,
    replaced: Mapping[Path, str] | None = None,
    added: Mapping[str, Path | bytes] | None = None,
) -> str:
    """A base64 tar.gz of an MCP server project, as the runner installs and starts it.

    Unlike an Arcade archive, it keeps ``uv.lock`` (the runner installs from it) and any
    directory named ``build`` or ``dist``, which may be the server's own package. Hidden
    files (``.env``, ``.git``, ``.venv``), virtual environments, caches and egg-info stay
    behind. ``runner_settings`` becomes ``.arcade/deploy.json``, replacing any copy in the
    project, since the CLI is its only author. ``replaced`` and ``added`` are as for
    ``create_package_archive``.
    """
    if not project_dir.is_dir():
        raise ValueError(f"Package directory not found: {project_dir}")
    root = project_dir.resolve()

    def exclude(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
        relative = Path(tarinfo.name).parts[1:]
        if any(
            part.startswith(".") or part == "__pycache__" or part.endswith((".egg-info", ".pyc"))
            for part in relative
        ):
            return None
        if tarinfo.isdir() and (root.joinpath(*relative) / "pyvenv.cfg").is_file():
            return None
        return _without_packed(tarinfo, root, replaced, added)

    byte_stream = io.BytesIO()
    with tarfile.open(fileobj=byte_stream, mode="w:gz") as tar:
        tar.add(root, arcname=project_dir.name, filter=exclude)
        if runner_settings is not None:
            _add_runner_settings(tar, project_dir.name, runner_settings)
        _add_packed(tar, project_dir.name, root, replaced, added)
    return base64.b64encode(byte_stream.getvalue()).decode("utf-8")


def archive_uncompressed_size(archive: str) -> int:
    """The total size of the files in a base64 tar.gz archive, uncompressed."""
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(archive)), mode="r:gz") as tar:
        return sum(member.size for member in tar.getmembers() if member.isfile())


def _without_packed(
    tarinfo: tarfile.TarInfo,
    root: Path,
    replaced: Mapping[Path, str] | None,
    added: Mapping[str, Path | bytes] | None,
) -> tarfile.TarInfo | None:
    """Leave out the project's copy of a file the CLI packs itself."""
    relative = Path(*Path(tarinfo.name).parts[1:]) if len(Path(tarinfo.name).parts) > 1 else None
    if relative is None:
        return tarinfo
    if replaced and (root / relative) in replaced:
        return None
    for path in added or {}:
        directory = Path(path).parent
        if relative == Path(path) or (
            directory != Path(".") and relative.is_relative_to(directory)
        ):
            return None
    return tarinfo


def _add_packed(
    tar: tarfile.TarFile,
    name: str,
    root: Path,
    replaced: Mapping[Path, str] | None,
    added: Mapping[str, Path | bytes] | None,
) -> None:
    now = int(time.time())
    for path, text in sorted((replaced or {}).items()):
        _add_bytes(tar, f"{name}/{path.relative_to(root).as_posix()}", text.encode(), now)
    for relative, content in sorted((added or {}).items()):
        arcname = f"{name}/{relative}"
        if isinstance(content, Path):
            info = tar.gettarinfo(str(content), arcname=arcname)
            info.mode, info.uid, info.gid, info.uname, info.gname = 0o644, 0, 0, "", ""
            with content.open("rb") as f:
                tar.addfile(info, f)
        else:
            _add_bytes(tar, arcname, content, now)


def _add_bytes(tar: tarfile.TarFile, arcname: str, payload: bytes, mtime: int) -> None:
    info = tarfile.TarInfo(arcname)
    info.size, info.mode, info.mtime = len(payload), 0o644, mtime
    tar.addfile(info, io.BytesIO(payload))


def _add_runner_settings(tar: tarfile.TarFile, root: str, runner_settings: str) -> None:
    payload = runner_settings.encode()
    settings = tarfile.TarInfo(f"{root}/{RUNNER_SETTINGS_PATH}")
    settings.size, settings.mode, settings.mtime = len(payload), 0o644, int(time.time())
    tar.addfile(settings, io.BytesIO(payload))


def _resolve_server_process_stdio(debug: bool) -> tuple[int | None, int | None]:
    """Choose stdout/stderr targets for the temporary validation server process.

    ``arcade deploy`` starts a short-lived child server to validate the
    entrypoint before uploading.  The child's stdout/stderr must be handled
    carefully:

    * **Normal mode** (``debug=False``): the CLI doesn't display child output,
      so both streams are sent to ``subprocess.DEVNULL``.  This prevents a
      chatty child from filling the OS pipe buffer and blocking — which
      manifests as intermittent health-check timeouts, especially on Windows
      where the default pipe buffer is only 4 KiB.
    * **Debug mode** (``debug=True``): both streams are inherited from the
      parent process (``None``), so the user sees live startup logs in their
      terminal for troubleshooting.

    Returns:
        ``(stdout_target, stderr_target)`` — each is either
        ``subprocess.DEVNULL`` or ``None`` (inherit).
    """
    if debug:
        return None, None

    return subprocess.DEVNULL, subprocess.DEVNULL


def start_server_process(
    entrypoint: str,
    debug: bool = False,
    *,
    worker_secret: str,
    python: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.Popen, int]:
    """
    Start the MCP server process on a random port.

    Args:
        entrypoint: Path to the entrypoint file that runs the MCPApp instance
        debug: Whether to show debug information
        worker_secret: The secret that signs requests to the server's /worker/* routes
        python: The interpreter to run it with; by default the project's .venv, else the
            system Python
        env: Values to add to its environment, such as the declared environment and secrets

    Returns:
        Tuple of (process, port)

    Raises:
        ValueError: If the server process exits immediately
    """
    port = random.randint(8000, 9000)  # noqa: S311

    # override MCPApp.run() settings
    env = {
        **os.environ,
        **(env or {}),
        "ARCADE_SERVER_HOST": "localhost",
        "ARCADE_SERVER_PORT": str(port),
        "ARCADE_SERVER_TRANSPORT": "http",
        "ARCADE_AUTH_DISABLED": "false",
        "ARCADE_WORKER_SECRET": worker_secret,
        "ARCADE_WORKER_SECRETS": "",
    }

    # Use the project's Python environment, not the CLI's isolated environment.
    # find_python_interpreter() looks for .venv/bin/python in cwd, falling back to sys.executable.
    # This ensures the server runs in the project's environment even when the CLI is installed
    # in an isolated environment (e.g., via 'uv tool install arcade-mcp').
    project_python = python or find_python_interpreter()
    cmd = [str(project_python), entrypoint]

    creationflags = get_windows_no_window_creationflags(new_process_group=True)

    stdout_target, stderr_target = _resolve_server_process_stdio(debug)

    process = subprocess.Popen(
        cmd,
        stdout=stdout_target,
        stderr=stderr_target,
        text=True,
        env=env,
        creationflags=creationflags,
    )

    # Check for immediate failure on startup.
    # stdout/stderr are either DEVNULL (non-debug) or inherited (debug), so
    # communicate() returns (None, None) in both cases — there is nothing to
    # capture.  Surface a context-appropriate hint to the user instead.
    time.sleep(0.5)
    if process.poll() is not None:
        if debug:
            raise ValueError(
                "Server process exited immediately. Check the server output above for details."
            )
        raise ValueError(
            "Server process exited immediately. Re-run with --debug to see server startup logs."
        )

    return process, port


def wait_for_health(
    base_url: str, process: subprocess.Popen, timeout: int = 30, debug: bool = False
) -> None:
    """
    Wait for the server to become healthy.

    Args:
        base_url: Base URL of the server
        process: The server process
        timeout: Maximum time to wait in seconds
        debug: Whether debug mode is active (affects the hint in the error message)

    Raises:
        ValueError: If the server exits or doesn't become healthy within timeout
    """
    health_url = f"{base_url}/worker/health"
    start_time = time.time()
    is_healthy = False
    failure = f"Server failed to become healthy within {timeout} seconds."

    while time.time() - start_time < timeout:
        try:
            response = httpx.get(health_url, timeout=2.0, trust_env=False)
            if response.status_code == 200:
                is_healthy = True
                break
        except (httpx.ConnectError, httpx.TimeoutException):
            pass
        except Exception:
            console.print("  Health check failed. Trying again...", style="dim")
        if process.poll() is not None:
            failure = "Server process exited before it became healthy."
            break
        time.sleep(0.5)

    if not is_healthy:
        stop_process_tree(process)

        # stdout/stderr are DEVNULL (non-debug) or inherited (debug), so there is
        # no output to show — build a context-appropriate message.
        if debug:
            error_msg = f"{failure} Check the server output above for details."
        else:
            error_msg = f"{failure} Re-run with --debug to see server startup logs."
        raise ValueError(error_msg)

    console.print("✓ Server is healthy", style="green")


def get_server_info(base_url: str) -> tuple[str, str]:
    """
    Extract server name and version via the MCP initialize endpoint.

    Args:
        base_url: Base URL of the server

    Returns:
        Tuple of (server_name, server_version)

    Raises:
        ValueError: If server info extraction fails
    """
    mcp_url = f"{base_url}/mcp"

    initialize_request = MCPInitializeRequest(
        id=1,
        params=MCPInitializeParams(
            clientInfo=MCPClientInfo(name="arcade-deploy-client", version="1.0.0"),
            protocolVersion="2025-06-18",
        ),
    )

    # Per MCP 2025-11-25 transports.mdx section 2, every POST to the MCP endpoint
    # MUST advertise BOTH ``application/json`` and ``text/event-stream`` in
    # the Accept header -- the server MAY respond with an SSE stream.
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }

    try:
        mcp_response = httpx.post(
            mcp_url,
            json=initialize_request.model_dump(),
            headers=headers,
            timeout=10.0,
            trust_env=False,
        )
        mcp_response.raise_for_status()
        mcp_data = mcp_response.json()

        server_name = mcp_data["result"]["serverInfo"]["name"]
        server_version = mcp_data["result"]["serverInfo"]["version"]

        console.print(f"✓ Found server name: {server_name}", style="green")
        console.print(f"✓ Found server version: {server_version}", style="green")

    except Exception as e:
        raise ValueError(f"Failed to extract server info from /mcp endpoint: {e}") from e
    else:
        return server_name, server_version


def _worker_auth_headers(worker_secret: str) -> dict[str, str]:
    """Sign a request to a worker the way the Arcade Engine does."""
    with warnings.catch_warnings():
        # PyJWT warns about a short secret, and a project's own may be one.
        warnings.simplefilter("ignore")
        token = jwt.encode(
            {"aud": "worker", "ver": "1", "exp": int(time.time()) + 60},
            worker_secret,
            algorithm="HS256",
        )
    return {"Authorization": f"Bearer {token}"}


def _dotenv_worker_secrets(entrypoint: str) -> list[tuple[Path, str]]:
    """
    ``ARCADE_WORKER_SECRET`` in each .env from the entrypoint's directory up, nearest first.

    The search goes above the project's pyproject.toml, as python-dotenv's own does: in a
    monorepo the server may load the .env at the repository's root.
    """
    found: list[tuple[Path, str]] = []
    for directory in Path(entrypoint).resolve().parents:
        env_path = directory / ".env"
        try:
            values = dotenv_values(env_path) if env_path.is_file() else {}
        except (OSError, UnicodeDecodeError):
            continue
        secret = values.get("ARCADE_WORKER_SECRET")
        if secret is not None:
            found.append((env_path, secret))
    return found


def _project_worker_secrets(entrypoint: str, process: subprocess.Popen, port: int) -> list[str]:
    """
    The secrets the project's own code may have put in place of the one it was started with.

    A token signed with one of these works on every server that shares it, so this raises
    ``ValueError`` unless ``process`` is what answers on ``port``.
    """
    if not answers_on_loopback(process.pid, port):
        raise ValueError(
            f"another program on this computer is using port {port}, which was picked at random "
            "for this check. Run the deploy again."
        )
    candidates = [
        os.environ.get("ARCADE_WORKER_SECRET"),
        *(secret for _, secret in _dotenv_worker_secrets(entrypoint)),
    ]
    return list(dict.fromkeys(secret for secret in candidates if secret))


def _fetch_worker_tools(
    base_url: str, worker_secret: str, project_secrets: Callable[[], list[str]] = list
) -> list[dict]:
    """
    List a server's tools through the worker API.

    The server's own code runs after the environment it was started with, so it can replace
    the values set there, for example by calling ``load_dotenv(override=True)``. It may then
    accept unsigned requests, or only ones signed with the project's own secret.
    """
    tools_url = f"{base_url}/worker/tools"

    def get_tools(headers: dict[str, str] | None = None) -> httpx.Response:
        # Go straight to the server: a proxy from the environment would see the token.
        return httpx.get(tools_url, headers=headers, timeout=10.0, trust_env=False)

    response = get_tools()
    if response.status_code == 200:
        console.print(
            "[!] The server's own code turned worker auth off. While it was being validated, "
            "any program on this computer could run its tools. Remove ARCADE_AUTH_DISABLED "
            "from the values the server loads itself, or don't let them replace the "
            "environment: load_dotenv(override=False).",
            style="yellow",
            markup=False,
        )
        tools: list[dict] = response.json()
        return tools

    if response.status_code in (401, 403):
        response = get_tools(_worker_auth_headers(worker_secret))

    if response.status_code in (401, 403):
        for secret in project_secrets():
            response = get_tools(_worker_auth_headers(secret))
            if response.status_code not in (401, 403):
                break

    if response.status_code in (401, 403):
        raise ValueError(
            "the server refused the secret it was started with. Its own code probably replaces "
            "ARCADE_WORKER_SECRET, for example with load_dotenv(override=True). Use "
            "load_dotenv(override=False), or remove ARCADE_WORKER_SECRET from the file it loads. "
            "To deploy without this check, pass --skip-validate, and upload the server's secrets "
            "with --secrets all or `arcade secret set`."
        )
    response.raise_for_status()
    signed_tools: list[dict] = response.json()
    return signed_tools


def get_required_secrets(
    base_url: str,
    server_name: str,
    server_version: str,
    debug: bool = False,
    *,
    worker_secret: str,
    project_secrets: Callable[[], list[str]] = list,
) -> set[str]:
    """
    Extract required secrets from the /worker/tools endpoint.

    Args:
        base_url: Base URL of the server
        server_name: Name of the server (for display purposes)
        server_version: Version of the server (for display purposes)
        debug: Whether to show debug information
        worker_secret: The secret the server was started with
        project_secrets: Returns the secrets the server's own code may have replaced it with;
            called only when the server refuses ``worker_secret``

    Returns:
        Set of required secret keys

    Raises:
        ValueError: If secrets extraction fails
    """
    try:
        tools_data = _fetch_worker_tools(base_url, worker_secret, project_secrets)

        required_secrets = set()
        for tool in tools_data:
            if (
                "requirements" in tool
                and tool["requirements"]
                and "secrets" in tool["requirements"]
                and tool["requirements"]["secrets"]
            ):
                for secret in tool["requirements"]["secrets"]:
                    if secret.get("key"):
                        # A tool author controls this key, and it ends up in an API path.
                        required_secrets.add(validate_secret_key(secret["key"]))

        console.print(f"✓ Found {len(tools_data)} tools", style="green")

    except Exception as e:
        raise ValueError(f"Failed to extract tool secrets from /worker/tools endpoint: {e}") from e
    else:
        return required_secrets


def verify_server_and_get_metadata(
    entrypoint: str,
    debug: bool = False,
    *,
    python: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str, str, set[str]]:
    """
    Start the server, verify it's healthy, and extract metadata.

    This function orchestrates:
    1. Starting the server on a random port
    2. Waiting for the server to become healthy
    3. Extracting server name and version via POST /mcp (initialize method)
    4. Extracting required secrets via GET /worker/tools
    5. Stopping the server
    6. Returning the metadata

    Args:
        entrypoint: Path to the entrypoint file that runs the MCPApp instance
        debug: Whether to show debug information
        python: The interpreter to run the server with (see ``start_server_process``)
        env: Values to add to the server's environment

    Returns:
        Tuple of (server_name, server_version, required_secrets_set)

    Raises:
        ValueError: If the server fails to start or metadata extraction fails
    """
    worker_secret = token_urlsafe(32)
    process, port = start_server_process(
        entrypoint, debug, worker_secret=worker_secret, python=python, env=env
    )
    console.print(f"✓ Server started on port {port}", style="green")
    base_url = f"http://127.0.0.1:{port}"

    try:
        try:
            wait_for_health(base_url, process, debug=debug)
        except ValueError as e:
            blank = next(
                (p for p, secret in _dotenv_worker_secrets(entrypoint) if not secret), None
            )
            if blank is None:
                raise
            raise ValueError(
                f"{e} {blank} sets a blank ARCADE_WORKER_SECRET. If the server loads that file "
                "over its environment, for example with load_dotenv(override=True), it can't "
                "start. Remove that line, or use load_dotenv(override=False)."
            ) from e

        server_name, server_version = get_server_info(base_url)

        required_secrets = get_required_secrets(
            base_url,
            server_name,
            server_version,
            debug,
            worker_secret=worker_secret,
            project_secrets=lambda: _project_worker_secrets(entrypoint, process, port),
        )
        console.print(f"✓ Found {len(required_secrets)} required secret(s)", style="green")

        return server_name, server_version, required_secrets

    finally:
        # Always stop the server, with any process it started, such as a reloader's child.
        stop_process_tree(process)

        if debug:
            console.print("✓ Server stopped", style="green")


def upsert_secrets_to_engine(
    engine_url: str,
    secrets: set[str],
    debug: bool = False,
) -> None:
    """
    Upsert secrets to the Arcade Engine.

    Args:
        engine_url: The base URL of the Arcade Engine
        secrets: Set of secret keys to upsert
        debug: Whether to show debug information
    """
    if not secrets:
        return

    client = httpx.Client(headers=get_auth_headers())

    for secret_key in sorted(secrets):
        try:
            secret_path = secret_url_path(secret_key)
        except ValueError as e:
            console.print(f"❌ Skipping secret upload: {e}", style="red")
            continue

        secret_value = os.getenv(secret_key)

        if secret_value:
            console.print(
                f"✓ Uploading '{secret_key}' with value ending in ...{secret_value[-4:]}",
                style="green",
            )
        else:
            console.print(
                f"⚠️  Secret '{secret_key}' not found in environment, skipping upload.",
                style="yellow",
            )
            continue

        try:
            # Upsert secret to engine
            url = get_org_scoped_url(engine_url, secret_path)
            response = client.put(
                url,
                json={"description": "Secret set via CLI", "value": secret_value},
                timeout=30,
            )
            response.raise_for_status()
            console.print(f"✓ Secret '{secret_key}' uploaded", style="green")
        except httpx.HTTPStatusError as e:
            exit_if_strong_authentication_required(e)
            error_msg = f"Failed to upload secret '{secret_key}': HTTP {e.response.status_code}"
            if debug:
                console.print(f"❌ {error_msg}: {e.response.text}", style="red")
            else:
                console.print(f"❌ {error_msg}", style="red")
        except Exception as e:
            error_msg = f"Failed to upload secret '{secret_key}': {e}"
            console.print(f"❌ {error_msg}", style="red")

    client.close()


def deploy_server_to_engine(
    engine_url: str,
    deployment_request: dict,
    debug: bool = False,
) -> dict:
    """
    Deploy the server to Arcade Engine.

    Args:
        engine_url: The base URL of the Arcade Engine
        deployment_request: The deployment request payload
        debug: Whether to show debug information

    Returns:
        The response JSON from the deployment API

    Raises:
        httpx.HTTPStatusError: If the deployment request fails
        httpx.ConnectError: If connection to the engine fails
    """
    url = get_org_scoped_url(engine_url, "/deployments")
    client = httpx.Client(headers=get_auth_headers(), timeout=DEPLOY_TIMEOUT_SECONDS)

    try:
        response = client.post(url, json=deployment_request)
        response.raise_for_status()
        return cast(dict, response.json())
    except httpx.TimeoutException as e:
        raise ValueError(
            f"Deployment request timed out. This is often caused by a large deployment "
            f"package. Try reducing package size by removing unnecessary files "
            f"(data files, large assets, etc.) from your project directory. "
            f"Current timeout: {DEPLOY_TIMEOUT_SECONDS}s. Details: {e}"
        ) from e
    except httpx.ConnectError as e:
        raise ValueError(f"Failed to connect to Arcade Engine at {engine_url}: {e}") from e
    except httpx.HTTPStatusError as e:
        error_detail = ""
        try:
            error_json = e.response.json()
            error_detail = f": {error_json}"
        except Exception:
            error_detail = f": {e.response.text}"

        raise ValueError(
            f"Deployment failed with HTTP {e.response.status_code}{error_detail}"
        ) from e
    finally:
        client.close()


def _load_env_file() -> Path | None:
    """Load the nearest .env (searching upward) without overriding the environment."""
    console.print("\nSearching for .env file...", style="dim")
    env_path = find_env_file()
    if env_path is not None:
        load_dotenv(env_path, override=False)
        console.print(f"✓ Loaded environment from {env_path}", style="green")
    else:
        console.print("[!] No .env file found in current or parent directories", style="yellow")
    return env_path


def deploy_server_logic(
    entrypoint: str,
    skip_validate: bool,
    server_name: str | None,
    server_version: str | None,
    secrets: str,
    host: str | None,
    port: int | None,
    force_tls: bool,
    force_no_tls: bool,
    debug: bool,
    provider: str | None = None,
    bundle_dependencies: str | None = None,
) -> None:
    """
    Main logic for deploying an MCP server to Arcade Engine.

    Args:
        entrypoint: Path (relative to project root) to the entrypoint file that runs the MCPApp instance.
                    This file must execute the `run()` method on your `MCPApp` instance when invoked directly.
        skip_validate: Skip running the server locally for health/metadata checks.
        server_name: Explicit server name to use when --skip-validate is set.
        server_version: Explicit server version to use when --skip-validate is set.
        secrets: How to upsert secrets before deploy.
        host: Arcade Engine host
        port: Arcade Engine port (optional)
        force_tls: Force TLS connection
        force_no_tls: Disable TLS connection
        debug: Show debug information
        bundle_dependencies: ``--bundle-dependencies``: off, private or all, overriding
            the deploy config; ``None`` leaves it to the deploy config.
    """
    # Step 1: Validate user is logged in
    console.print("\nValidating user is logged in...", style="dim")
    active = resolve_active_context()
    if active.is_ci:
        user_email = "CI"
        console.print("✓ Using ARCADE_URL and ARCADE_API_KEY from the environment", style="green")
    else:
        config = validate_and_get_config()
        user_email = (config.user.email if config.user else None) or "User"
        console.print(f"✓ {user_email} is logged in", style="green")
    engine_url = resolve_engine_base_url(host, port, force_tls, force_no_tls)
    current_dir = Path.cwd()

    from arcade_cli.deploy_mcp import deploy_mcp_server, deploys_mcp_server

    if deploys_mcp_server(current_dir):
        env_file = _load_env_file()
        deploy_mcp_server(
            current_dir,
            engine_url,
            skip_validate=skip_validate,
            server_name=server_name,
            server_version=server_version,
            secrets=secrets,
            debug=debug,
            provider=provider,
            env_file=env_file,
            bundle_dependencies=bundle_dependencies,
        )
        return

    # Step 2: Validate necessary files exist in the correct location
    console.print("\nValidating pyproject.toml exists in current directory...", style="dim")
    pyproject_path = current_dir / "pyproject.toml"

    if not pyproject_path.exists():
        raise FileNotFoundError(
            f"pyproject.toml not found at {pyproject_path}\n"
            "Please run this command from the root of your MCP server package (the same directory that contains pyproject.toml)."
        )
    console.print(f"✓ pyproject.toml found at {pyproject_path}", style="green")
    console.print("\nValidating entrypoint file exists at the specified location...", style="dim")
    entrypoint_path = current_dir / entrypoint
    if not entrypoint_path.exists():
        raise FileNotFoundError(
            f"Entrypoint file not found at {entrypoint_path}\n"
            "Please specify the correct entrypoint file using the --entrypoint/-e flag.\n"
            "For example: arcade deploy -e src/my_server/server.py"
        )
    console.print(f"✓ Entrypoint file found at {entrypoint_path}", style="green")

    # Step 3: Load .env file if it exists (searches upward through parent directories)
    env_path = _load_env_file()

    # Step 3b: Read the deploy config and check the project before anything is uploaded
    from arcade_cli.deploy_arcade import prepare_arcade_deploy

    arcade_deploy = prepare_arcade_deploy(
        current_dir,
        engine_url,
        secrets=secrets,
        skip_validate=skip_validate,
        bundle_dependencies=bundle_dependencies,
    )
    # Without validation there are no tools to read project secrets from.
    if skip_validate and secrets == "auto":
        secrets = "skip"

    # Step 4: Verify server and extract metadata (or skip if --skip-validate)
    required_secrets_from_validation: set[str] = set()

    if skip_validate:
        console.print("\n[!] Skipping server validation (--skip-validate set)", style="yellow")
        # Use the provided server_name and server_version
        # These are guaranteed to be set due to validation in main.py
        if server_name is None:
            raise ValueError("server_name must be provided when skip_validate is True")
        if server_version is None:
            raise ValueError("server_version must be provided when skip_validate is True")

        console.print(f"✓ Using server name: {server_name}", style="green")
        console.print(f"✓ Using server version: {server_version}", style="green")
    else:
        console.print(
            "\nValidating server is healthy and extracting metadata before deploying...",
            style="dim",
        )
        try:
            server_name, server_version, required_secrets_from_validation = (
                verify_server_and_get_metadata(
                    entrypoint,
                    debug=debug,
                    python=arcade_deploy.python,
                    env=arcade_deploy.local_environment,
                )
            )
        except Exception as e:
            raise ValueError(
                f"Server verification failed: {e}\n"
                "Please ensure your server starts correctly before deploying."
            ) from e

    # Step 5: Determine which secrets to upsert based on --secrets flag
    secrets_to_upsert: set[str] = set()

    if secrets == "skip":
        console.print("\n[!] Skipping secret upload (--secrets skip)", style="yellow")
    elif secrets == "all" and env_path is not None:
        console.print("\nUploading ALL secrets from .env file...", style="dim")
        secrets_to_upsert = arcade_deploy.project_secrets(set(load_env_file(str(env_path)).keys()))
        if secrets_to_upsert:
            console.print(f"✓ Found {len(secrets_to_upsert)} secret(s) in .env file", style="green")
            upsert_secrets_to_engine(engine_url, secrets_to_upsert, debug)
        else:
            console.print("[!] No secrets found in .env file", style="yellow")
    elif secrets == "auto":
        # Only upload required secrets discovered during validation
        required_secrets_from_validation = arcade_deploy.project_secrets(
            required_secrets_from_validation
        )
        if required_secrets_from_validation:
            console.print(
                f"\nUploading {len(required_secrets_from_validation)} required secret(s) to Arcade...",
                style="dim",
            )
            upsert_secrets_to_engine(engine_url, required_secrets_from_validation, debug)
        else:
            console.print("\n✓ No required secrets found", style="green")

    # Step 6: Create tar.gz archive of current directory
    console.print("\nCreating deployment package...", style="dim")
    from arcade_cli.deploy_bundle import BundleRefusedError
    from arcade_cli.deploy_mcp import pack_with_bundling

    try:
        archive_base64 = pack_with_bundling(
            arcade_deploy.bundling,
            current_dir,
            "arcade",
            lambda **packed: create_package_archive(
                current_dir, arcade_deploy.runner_settings, **packed
            ),
        )
        archive_size_kb = len(archive_base64) * 3 / 4 / 1024  # base64 is ~4/3 larger
        console.print(f"✓ Package created ({archive_size_kb:.1f} KB)", style="green")
    except BundleRefusedError:
        raise
    except Exception as e:
        raise ValueError(f"Failed to create package archive: {e}") from e

    # Step 7: Send deployment request to engine
    is_update = False
    try:
        toolkit_bundle = ToolkitBundle(
            name=server_name,
            version=server_version,
            bytes=archive_base64,
            type="mcp",
            entrypoint=entrypoint,
        )
        deployment_toolkits = DeploymentToolkits(bundles=[toolkit_bundle])
        values = arcade_deploy.values
        environment = values.environment if values else None
        deployment_secrets = values.secrets if values else None

        if server_already_exists(engine_url, server_name):
            is_update = True
            update_request = UpdateDeploymentRequest(
                description="MCP Server deployed via CLI",
                toolkits=deployment_toolkits,
                environment=environment,
                secrets=deployment_secrets,
            )
            update_deployment(engine_url, server_name, update_request.model_dump(), debug)
        else:
            create_request = CreateDeploymentRequest(
                name=server_name,
                description="MCP Server deployed via CLI",
                toolkits=deployment_toolkits,
                provider=provider,
                environment=environment,
                secrets=deployment_secrets,
            )
            deploy_server_to_engine(engine_url, create_request.model_dump(), debug)
    except Exception as e:
        raise ValueError(f"Deployment failed: {e}") from e

    # Step 8: Monitor deployment with live status and logs
    project_secrets = secrets_to_upsert | required_secrets_from_validation
    sent_secrets = [
        *(deployment_secrets or {}).values(),
        *(os.environ.get(name, "") for name in project_secrets),
    ]
    watch_rollout(engine_url, server_name, debug, is_update, secrets=sent_secrets)


def watch_rollout(
    engine_url: str,
    server_name: str,
    debug: bool,
    is_update: bool,
    *,
    secrets: Iterable[str] = (),
) -> None:
    """Show the rollout until it settles; raise unless the server ends up running.

    ``secrets`` are the secret values this deploy knows. A failed release's reason can quote
    the server's output, so they are redacted from it.
    """
    outcome, all_logs = asyncio.run(
        _monitor_deployment_with_logs(engine_url, server_name, debug, is_update)
    )
    final_status = outcome["status"]
    reason = outcome["error"].strip()

    if final_status == "running":
        console.print("\n✓ Deployment successful! Server is running.", style="bold green")
        if outcome["authorization_required"]:
            print_sign_in_needed(engine_url, server_name)
    elif final_status == "degraded":
        console.print(
            "\n✗ Deployment degraded. The previous release is still serving.", style="bold red"
        )
    elif reason:
        console.print("\n✗ Deployment failed.", style="bold red")
    else:
        console.print("\n✗ Deployment failed. Check logs for details.", style="bold red")
    if reason and final_status != "running":
        print_failure_reason(outcome["error"], secrets)

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if all_logs and interactive and Confirm.ask("\nView full deployment logs?", default=False):
        with console.pager(styles=True):
            console.print("[bold]Full Deployment Logs[/bold]\n", style="cyan")
            for i, log_line in enumerate(all_logs, 1):
                console.print(f"{i:4d} | {log_line}", style="dim")

    if final_status != "running":
        raise ValueError(f"Deployment for '{server_name}' ended in status '{final_status}'.")
