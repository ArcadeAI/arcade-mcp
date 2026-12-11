"""Package indexes: keeping their credentials out of bundles, and using the author's own.

The runner installs from the files in the bundle, so a password or token in an index URL
there is uploaded with it. ``refuse_index_credentials`` refuses that before anything is
uploaded, whether or not dependencies are bundled. The credential belongs in the author's or
CI's own uv or pip config, which the CLI reads on their machine and never uploads.

``AuthorIndexes`` is that config: the indexes uv and pip are set up with on the deployer's
machine (environment, uv.toml, pyproject's ``[tool.uv]``, pip.conf), so the wheel check and
dependency bundling resolve private packages as the author's own installs do, and bundling
can download them with the same credentials.
"""

from __future__ import annotations

import configparser
import contextlib
import json
import netrc
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from arcade_cli.deploy_checks import ProjectCheckError, Protocol
from arcade_cli.start_command import load_toml

PYPI_INDEX = "https://pypi.org/simple"
# Hosts that serve public PyPI's files and pages.
PYPI_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org", "pypi.python.org"})

# A URL with userinfo: ``scheme://userinfo@``. The userinfo can't hold a slash, and runs to
# the last ``@`` before the host, as URL parsers read it, so a password holding ``@`` is
# redacted whole.
_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?P<userinfo>[^/\s\"'<>]+)@")
_INCLUDE = re.compile(r"^(?:-r|--requirement|-c|--constraint)(?:\s*=\s*|\s+)(\S+)$")
INDEX_OPTION = re.compile(
    r"^(--index-url|-i|--extra-index-url|--find-links|-f|--no-index)(?:\s*=\s*|\s+|$)(\S*)$"
)


# Credentials in the bundle


@dataclass(frozen=True)
class CredentialFinding:
    """A URL with credentials in a file the bundle carries."""

    file: str
    line: int
    url: str  # redacted


def find_credentials(files: Iterable[tuple[str, str]]) -> list[CredentialFinding]:
    """The URLs with a password or token among ``(file name, text)`` pairs.

    Any userinfo counts, except a bare user name in an SSH URL (``git+ssh://git@host``),
    which names an account rather than holding a secret. Lines ending in a backslash are
    joined to the next, as pip and uv read them, so a URL split across them is still found.
    """
    findings = []
    for name, text in files:
        for number, line in _logical_lines(text):
            for match in _USERINFO.finditer(line):
                scheme, userinfo = match.group("scheme").lower(), match.group("userinfo")
                if "ssh" in scheme and ":" not in userinfo:
                    continue
                findings.append(CredentialFinding(name, number, _redacted_url(line, match)))
    return findings


def _logical_lines(text: str) -> list[tuple[int, str]]:
    """The lines with backslash continuations joined, each with its first line's number."""
    lines: list[tuple[int, str]] = []
    pending: list[str] = []
    start = 1
    for number, line in enumerate(text.splitlines(), start=1):
        if not pending:
            start = number
        if line.endswith("\\"):
            pending.append(line[:-1])
            continue
        lines.append((start, "".join([*pending, line])))
        pending = []
    if pending:
        lines.append((start, "".join(pending)))
    return lines


def _redacted_url(line: str, match: re.Match[str]) -> str:
    userinfo = match.group("userinfo")
    user, has_password, _ = userinfo.partition(":")
    shown = f"{user}:***" if has_password else "***"
    rest = re.match(r"[^\s\"'<>,\]]*", line[match.end() :])
    return f"{match.group('scheme')}://{shown}@{rest.group(0) if rest else ''}"


def bundle_install_files(project_dir: Path, protocol: Protocol) -> list[Path]:
    """The files in the bundle that the runner's installers read, and that name indexes.

    requirements.txt and its includes, fastmcp.json and its requirements file,
    pyproject.toml, uv.toml, and for an MCP server uv.lock (an Arcade server's bundle
    leaves ``*.lock`` behind). Includes outside the project aren't in the bundle.
    """
    root = project_dir.resolve()
    names = ["requirements.txt", "pyproject.toml", "uv.toml", "fastmcp.json"]
    if protocol == "mcp":
        names.append("uv.lock")
    files = [root / name for name in names if (root / name).is_file()]
    for requirements in requirements_files(project_dir):
        if requirements not in files:
            files.append(requirements)
    return files


def requirements_files(project_dir: Path) -> list[Path]:
    """requirements.txt, fastmcp.json's requirements file, and their ``-r``/``-c`` includes,
    inside the project."""
    root = project_dir.resolve()
    starts = [root / "requirements.txt"]
    fastmcp = _fastmcp_requirements(root)
    if fastmcp is not None:
        starts.append(fastmcp)
    found: list[Path] = []
    for start in starts:
        _walk_requirements(start, root, found)
    return found


def _walk_requirements(path: Path, root: Path, found: list[Path]) -> None:
    path = path.resolve()
    if path in found or not path.is_file() or not path.is_relative_to(root):
        return
    found.append(path)
    text = re.sub(r"\\\r?\n", " ", path.read_text(encoding="utf-8-sig"))
    for line in text.splitlines():
        include = _INCLUDE.match(re.sub(r"(^|\s)#.*", "", line).strip())
        if include:
            _walk_requirements(path.parent / include.group(1), root, found)


def _fastmcp_requirements(root: Path) -> Path | None:
    path = root / "fastmcp.json"
    if not path.is_file():
        return None
    with contextlib.suppress(ValueError, AttributeError):
        requirements = (
            json.loads(path.read_text(encoding="utf-8-sig")).get("environment") or {}
        ).get("requirements")
        if isinstance(requirements, str):
            return root / requirements
    return None


def refuse_index_credentials(
    project_dir: Path, protocol: Protocol, packed: Mapping[Path, str] | None = None
) -> None:
    """Refuse a bundle whose install files carry an index credential.

    ``packed`` holds the files whose packed copy differs from the project's (bundling strips
    index config from them), keyed by their resolved path. There's no off switch: a
    credential in a bundle is always wrong.
    """
    packed = packed or {}
    root = project_dir.resolve()
    files = []
    for path in bundle_install_files(project_dir, protocol):
        text = packed[path] if path in packed else path.read_text(encoding="utf-8-sig")
        files.append((path.relative_to(root).as_posix(), text))
    findings = find_credentials(files)
    if not findings:
        return
    where = "\n".join(f"  {f.file} line {f.line}: {f.url}" for f in findings)
    raise ProjectCheckError(
        "These URLs carry a password or token, which would be uploaded inside the bundle:\n"
        f"{where}\n"
        "Remove the credential from the URL and keep it in your own uv or pip config instead, "
        "for example UV_INDEX_<NAME>_USERNAME and UV_INDEX_<NAME>_PASSWORD for a named uv index, "
        "or a .netrc entry. For packages that only that index serves, set "
        'bundle_dependencies = "private" in [tool.arcade.deploy] so the CLI downloads them on '
        "this machine and the runner never contacts the index."
    )


# The author's own index config


@dataclass(frozen=True)
class Index:
    """An index the deployer's uv or pip is configured with."""

    url: str  # As configured, so it may hold credentials: never print or upload it.
    name: str | None = None
    explicit: bool = False
    default: bool = False
    source: str = ""

    @property
    def public_url(self) -> str:
        """The URL without credentials."""
        return strip_userinfo(self.url)


@dataclass
class AuthorIndexes:
    """The deployer's uv and pip index config.

    ``uv`` holds what uv reads by itself (its environment variables, uv.toml and the
    project's ``[tool.uv]``), ``pip`` what pip reads (``PIP_*`` and pip.conf), which uv
    ignores.
    """

    uv: list[Index] = field(default_factory=list)
    pip: list[Index] = field(default_factory=list)

    @property
    def all(self) -> list[Index]:
        return [*self.uv, *self.pip]

    def pip_index_args(self) -> list[str]:
        """pip's indexes as uv arguments, when uv has no index config of its own.

        uv ignores pip.conf and ``PIP_*``, so an author who installs with pip from a private
        index would otherwise see the check miss their private packages.
        """
        if any(not index.explicit for index in self.uv):
            return []
        args: list[str] = []
        for index in self.pip:
            args.extend(["--default-index" if index.default else "--index", index.url])
        return args

    def index_for(self, url: str) -> Index | None:
        """The configured index ``url`` belongs to: same origin, longest matching path."""
        target = _origin(url)
        candidates = [i for i in self.all if _origin(i.url) == target]
        if not candidates:
            return None
        path = urlsplit(url).path
        return max(
            candidates,
            key=lambda i: (path.startswith(urlsplit(i.url).path.rstrip("/")), len(i.url)),
        )

    def name_for(self, url: str) -> str | None:
        """The configured name of the index at ``url``, for uv's ``--index name=url``."""
        wanted = normalize_index_url(url)
        for index in self.all:
            if index.name and normalize_index_url(index.url) == wanted:
                return index.name
        return None


def pip_extra_index_warning(indexes: AuthorIndexes) -> str | None:
    """A warning about pip extra indexes, which invite dependency confusion."""
    extras = [index for index in indexes.pip if not index.default]
    if not extras:
        return None
    where = ", ".join(sorted({index.source for index in extras}))
    return (
        f"Your pip config sets extra-index-url ({where}). pip installs the highest version "
        "it finds on any index, so a public package with the same name as one of your "
        "private ones can win (dependency confusion). Use uv explicit indexes with "
        "[tool.uv.sources] for private packages instead."
    )


def bundle_extra_index_warning(project_dir: Path) -> str | None:
    """The same warning for ``--extra-index-url`` lines in the bundle's requirements files."""
    root = project_dir.resolve()
    found = []
    for path in requirements_files(project_dir):
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            option = INDEX_OPTION.match(re.sub(r"(^|\s)#.*", "", line).strip())
            if option and option.group(1) == "--extra-index-url":
                found.append(path.relative_to(root).as_posix())
                break
    if not found:
        return None
    return (
        f"{', '.join(found)} uses --extra-index-url. pip on the runner installs the highest "
        "version it finds on any index, so a public package with the same name as one of "
        "your private ones can win (dependency confusion). Use a single --index-url, or "
        'bundle the private packages with bundle_dependencies = "private".'
    )


def index_warnings(project_dir: Path) -> list[str]:
    """Warnings about extra indexes in the deployer's pip config and in the bundle."""
    warnings = [pip_extra_index_warning(load_author_indexes(project_dir))]
    warnings.append(bundle_extra_index_warning(project_dir))
    return [w for w in warnings if w]


def load_author_indexes(
    project_dir: Path,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> AuthorIndexes:
    """Read the deployer's uv and pip index config, as uv and pip would on this machine."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    indexes = AuthorIndexes()

    # uv's environment variables.
    for entry in env.get("UV_INDEX", "").split():
        indexes.uv.append(_named_index(entry, "UV_INDEX"))
    for name in ("UV_DEFAULT_INDEX", "UV_INDEX_URL"):
        if env.get(name):
            indexes.uv.append(Index(env[name].strip(), default=True, source=name))
    for entry in env.get("UV_EXTRA_INDEX_URL", "").split():
        indexes.uv.append(Index(entry, source="UV_EXTRA_INDEX_URL"))

    # The project's uv.toml, else pyproject's [tool.uv], then the user's and the system's
    # uv.toml. UV_CONFIG_FILE replaces all of them, and UV_NO_CONFIG drops them.
    root = project_dir.resolve()
    if not env.get("UV_NO_CONFIG") and not env.get("UV_CONFIG_FILE"):
        pyproject = root / "pyproject.toml"
        if not (root / "uv.toml").is_file() and pyproject.is_file():
            with contextlib.suppress(Exception):
                tool_uv = load_toml(pyproject).get("tool", {}).get("uv", {})
                indexes.uv.extend(_uv_settings_indexes(tool_uv, "pyproject.toml [tool.uv]"))
    for path in _uv_config_files(root, env, home):
        with contextlib.suppress(Exception):
            indexes.uv.extend(_uv_settings_indexes(load_toml(path), str(path)))

    # pip's environment variables, then its config files.
    if env.get("PIP_INDEX_URL"):
        indexes.pip.append(
            Index(env["PIP_INDEX_URL"].strip(), default=True, source="PIP_INDEX_URL")
        )
    for entry in env.get("PIP_EXTRA_INDEX_URL", "").split():
        indexes.pip.append(Index(entry, source="PIP_EXTRA_INDEX_URL"))
    # As pip does, each variable overrides only its own setting from the config files.
    indexes.pip.extend(
        _pip_config_indexes(
            env,
            home,
            main=not env.get("PIP_INDEX_URL"),
            extra=not env.get("PIP_EXTRA_INDEX_URL"),
        )
    )
    return indexes


def _named_index(entry: str, source: str) -> Index:
    name, sep, url = entry.partition("=")
    if sep and "://" not in name and re.fullmatch(r"[A-Za-z0-9._-]+", name):
        return Index(url, name=name, source=source)
    return Index(entry, source=source)


def _uv_settings_indexes(settings: Any, source: str) -> list[Index]:
    if not isinstance(settings, dict):
        return []
    found = []
    for entry in settings.get("index") or []:
        if isinstance(entry, dict) and isinstance(entry.get("url"), str):
            found.append(
                Index(
                    entry["url"],
                    name=entry.get("name") if isinstance(entry.get("name"), str) else None,
                    explicit=bool(entry.get("explicit")),
                    default=bool(entry.get("default")),
                    source=source,
                )
            )
    pip_settings: dict[str, Any] = settings["pip"] if isinstance(settings.get("pip"), dict) else {}
    for scope in (settings, pip_settings):
        if isinstance(scope.get("index-url"), str):
            found.append(Index(scope["index-url"], default=True, source=source))
        for url in scope.get("extra-index-url") or []:
            if isinstance(url, str):
                found.append(Index(url, source=source))
    return found


def _uv_config_files(root: Path, env: Mapping[str, str], home: Path) -> list[Path]:
    if env.get("UV_NO_CONFIG"):
        return []
    if env.get("UV_CONFIG_FILE"):
        return [Path(env["UV_CONFIG_FILE"])]
    files = [root / "uv.toml"]
    if sys.platform == "win32" and env.get("APPDATA"):
        files.append(Path(env["APPDATA"]) / "uv" / "uv.toml")
    else:
        config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
        files.append(config_home / "uv" / "uv.toml")
        files.append(Path("/etc/uv/uv.toml"))
    return [path for path in files if path.is_file()]


def _pip_config_indexes(
    env: Mapping[str, str], home: Path, *, main: bool = True, extra: bool = True
) -> list[Index]:
    """index-url and extra-index-url from pip's config files, the last file winning."""
    if env.get("PIP_CONFIG_FILE") == os.devnull:
        return []
    paths = _pip_global_files(env)
    # As pip does, an existing PIP_CONFIG_FILE replaces the user's files, and wins over all.
    config_file = Path(env["PIP_CONFIG_FILE"]) if env.get("PIP_CONFIG_FILE") else None
    if config_file is None or not config_file.is_file():
        paths += _pip_user_files(env, home)
    if env.get("VIRTUAL_ENV"):
        paths.append(Path(env["VIRTUAL_ENV"]) / _pip_file_name())
    if config_file is not None:
        paths.append(config_file)
    index: Index | None = None
    extras: list[Index] = []
    for path in paths:
        if not path.is_file():
            continue
        parser = configparser.RawConfigParser()
        with contextlib.suppress(configparser.Error, OSError, UnicodeDecodeError):
            parser.read(path, encoding="utf-8")
            for section in ("global", "install", "download"):
                if main and parser.has_option(section, "index-url"):
                    index = Index(
                        parser.get(section, "index-url").strip(), default=True, source=str(path)
                    )
                if extra and parser.has_option(section, "extra-index-url"):
                    extras = [
                        Index(url, source=str(path))
                        for url in parser.get(section, "extra-index-url").split()
                    ]
    return ([index] if index else []) + extras


def _pip_file_name() -> str:
    return "pip.ini" if sys.platform == "win32" else "pip.conf"


def _pip_global_files(env: Mapping[str, str]) -> list[Path]:
    if sys.platform == "win32":
        program_data = env.get("PROGRAMDATA")
        return [Path(program_data) / "pip" / "pip.ini"] if program_data else []
    if sys.platform == "darwin":
        # pip's site config on macOS is its site data directory, and /etc isn't read.
        if env.get("XDG_DATA_DIRS"):
            dirs = env["XDG_DATA_DIRS"].split(os.pathsep)
        else:
            # A Homebrew Python's pip reads {prefix}/share/pip first, then /Library.
            shares = [f"{prefix}/share" for prefix in _homebrew_prefixes(env)]
            dirs = [*shares, "/Library/Application Support"]
        return [Path(d) / "pip" / "pip.conf" for d in dirs if d]
    dirs = (env.get("XDG_CONFIG_DIRS") or "/etc/xdg").split(os.pathsep)
    return [*(Path(d) / "pip" / "pip.conf" for d in dirs if d), Path("/etc/pip.conf")]


# A Homebrew Python is a framework build linked from {prefix}/opt/python@X.Y, and a venv
# made from it keeps that as sys.base_prefix.
_HOMEBREW_PYTHON = re.compile(r"(?P<prefix>.+)/opt/python[^/]*/Frameworks/Python\.framework/.*")
_HOMEBREW_PREFIXES = ("/opt/homebrew", "/usr/local")


def _homebrew_prefixes(env: Mapping[str, str]) -> list[str]:
    """Homebrew prefixes whose Python the author's pip may run on, the likeliest last: it wins.

    The author's pip need not run on this CLI's interpreter, so HOMEBREW_PREFIX, which the
    shell's brew sets, wins over the interpreter's prefix. The standard prefixes are read
    only when neither is known, so a stray file there can't replace the author's index.
    """
    prefixes: list[str] = []
    if match := _HOMEBREW_PYTHON.fullmatch(sys.base_prefix):
        prefixes.append(match["prefix"])
    prefixes.append(env.get("HOMEBREW_PREFIX", ""))
    known = [p.rstrip("/") for p in prefixes if p.strip("/")]
    return list(dict.fromkeys(known or _HOMEBREW_PREFIXES))


def _pip_user_files(env: Mapping[str, str], home: Path) -> list[Path]:
    """The user's pip files, the legacy one first: the newer one wins."""
    if sys.platform == "win32":
        paths = [home / "pip" / "pip.ini"]
        if env.get("APPDATA"):
            paths.append(Path(env["APPDATA"]) / "pip" / "pip.ini")
        return paths
    paths = [home / ".pip" / "pip.conf"]
    if sys.platform == "darwin":
        # pip uses its Application Support directory when it exists, else ~/.config/pip.
        data_home = Path(env.get("XDG_DATA_HOME") or home / "Library" / "Application Support")
        if (data_home / "pip").is_dir():
            return [*paths, data_home / "pip" / "pip.conf"]
        return [*paths, home / ".config" / "pip" / "pip.conf"]
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    return [*paths, config_home / "pip" / "pip.conf"]


# URLs


def strip_userinfo(url: str) -> str:
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def userinfo(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return None
    return unquote(parts.username or ""), unquote(parts.password or "")


def normalize_index_url(url: str) -> str:
    return strip_userinfo(url).rstrip("/").lower()


def is_pypi(url: str | None) -> bool:
    """Whether ``url`` is public PyPI or one of its file hosts."""
    if not url:
        return False
    host = (urlsplit(url).hostname or "").lower()
    return host in PYPI_HOSTS


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    return (parts.scheme.lower(), (parts.hostname or "").lower(), parts.port)


# Credentials on this machine


def env_credentials(name: str, env: Mapping[str, str]) -> tuple[str, str] | None:
    """``UV_INDEX_<NAME>_USERNAME`` and ``_PASSWORD``, as uv reads them for a named index."""
    key = re.sub(r"[^A-Z0-9]", "_", name.upper())
    username = env.get(f"UV_INDEX_{key}_USERNAME")
    password = env.get(f"UV_INDEX_{key}_PASSWORD")
    if username is None and password is None:
        return None
    return username or "", password or ""


def netrc_credentials(url: str, env: Mapping[str, str], home: Path) -> tuple[str, str] | None:
    path = Path(env["NETRC"]) if env.get("NETRC") else home / ".netrc"
    if not path.is_file():
        return None
    try:
        entry = netrc.netrc(str(path)).authenticators(urlsplit(url).hostname or "")
    except (netrc.NetrcParseError, OSError):
        return None
    if entry is None:
        return None
    login, _, password = entry
    return login or "", password or ""
