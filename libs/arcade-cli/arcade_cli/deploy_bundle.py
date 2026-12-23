"""Bundle a server's dependencies as wheels built for the runner (``bundle_dependencies``).

With ``bundle_dependencies = "private"`` or ``"all"`` in ``[tool.arcade.deploy]``, or
``arcade deploy --bundle-dependencies``, the CLI downloads the server's dependencies as
wheels for the runner and packs them into the bundle under ``vendor/wheels``, with a
``manifest.json`` the runner installs from. The runner then installs those packages from the
files, pinned by hash, and never contacts the index they came from:

- ``private`` bundles the packages that come from an index other than public PyPI in the
  author's own uv or pip config. Everything else installs from PyPI on the runner, as today.
- ``all`` bundles every dependency, so the runner installs Python packages with no network.

Bundling runs after the local check of the server, in three steps:

1. Resolve exact versions for the runner's target: from uv.lock when the project has one,
   else from the declared requirements constrained to the versions installed locally.
2. Download the wheel for the runner's Python, platform and architecture, never this
   machine's, using the author's own index credentials. Check each wheel's tags against the
   target.
3. Refuse a bundled version that differs from what the local run used.

Index config is stripped from the packed copy of pyproject.toml and the requirements files,
so the runner doesn't try to reach the private index. The author's files aren't touched.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from packaging.markers import InvalidMarker, Marker, UndefinedComparison, UndefinedEnvironmentName
from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version

from arcade_cli.context import DeploymentsRunner
from arcade_cli.deploy_checks import ProjectCheckError, Protocol, declared_specs, install_source
from arcade_cli.deploy_indexes import (
    INDEX_OPTION,
    AuthorIndexes,
    env_credentials,
    is_pypi,
    load_author_indexes,
    netrc_credentials,
    requirements_files,
    strip_userinfo,
    userinfo,
)
from arcade_cli.deploy_wheels import (
    HINTS,
    UvRunner,
    _first_error,
    _index_options,
    _subprocess_runner,
    _uv_platform_suffix,
    author_index_args,
    find_uv,
)
from arcade_cli.start_command import load_toml

BundleMode = Literal["off", "private", "all"]
BUNDLE_MODES: tuple[BundleMode, ...] = ("off", "private", "all")

WHEELS_DIR = "vendor/wheels"
MANIFEST_PATH = f"{WHEELS_DIR}/manifest.json"
MANIFEST_VERSION = 1
# The Engine's caps: the bundle's files uncompressed (project files plus wheels), and the
# compressed upload. Wheels are zip files already, so the upload cap is the one wheels hit.
MAX_BUNDLE_BYTES = 256 * 1024 * 1024
MAX_UPLOAD_BYTES = 16 * 1024 * 1024

# Discovery names architectures as Go and Debian do; wheel tags spell them differently.
_WHEEL_ARCH = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}

_RESOLVE_TIMEOUT = 300
_DOWNLOAD_TIMEOUT = 300
_DOWNLOAD_WORKERS = 8
_LARGEST_LISTED = 5


class BundleRefusedError(ProjectCheckError):
    """Dependencies can't be bundled as asked; nothing is uploaded."""


# The runner's target


@dataclass(frozen=True)
class RunnerTarget:
    """What the bundled wheels must run on: the runner's Python, platform and architecture."""

    python: str  # major.minor, such as 3.12
    platform: str  # wheel platform tag without the architecture, such as manylinux_2_41
    arch: str  # wheel spelling: x86_64 or aarch64

    @property
    def label(self) -> str:
        return f"cp{self.python.replace('.', '')} / {self.platform} / {self.arch}"

    @property
    def uv_platform(self) -> str:
        suffix = _uv_platform_suffix(self.platform)
        if suffix is None:
            raise BundleRefusedError(
                f"Can't bundle: the runner's platform {self.platform} isn't one uv can target."
            )
        return f"{self.arch}-{suffix}"

    def tags(self) -> list[Tag]:
        """The wheel tags the runner accepts, best first."""
        major, minor = (int(part) for part in self.python.split(".")[:2])
        version = (major, minor)
        platforms = _platform_tags(self.platform, self.arch)
        interpreter = f"cp{major}{minor}"
        return [
            *cpython_tags(version, abis=[interpreter], platforms=platforms),
            *compatible_tags(version, interpreter, platforms),
        ]

    def marker_environment(self) -> dict[str, str]:
        return {
            "implementation_name": "cpython",
            "implementation_version": f"{self.python}.0",
            "os_name": "posix",
            "platform_machine": self.arch,
            "platform_python_implementation": "CPython",
            "platform_release": "",
            "platform_system": "Linux",
            "platform_version": "",
            "python_full_version": f"{self.python}.0",
            "python_version": self.python,
            "sys_platform": "linux",
        }

    def manifest(self) -> dict[str, str]:
        return {
            "python": self.python,
            "implementation": "cp",
            "platform": self.platform,
            "arch": self.arch,
        }


def _platform_tags(platform: str, arch: str) -> list[str]:
    """Platform tags for ``arch`` up to the runner's libc, newest first."""
    musl = re.fullmatch(r"musllinux_(\d+)_(\d+)", platform)
    if musl:
        major, minor = int(musl.group(1)), int(musl.group(2))
        return [f"musllinux_{major}_{m}_{arch}" for m in range(minor, -1, -1)]
    glibc = re.fullmatch(r"manylinux_(\d+)_(\d+)", platform)
    if platform == "manylinux2014":
        glibc_minor = 17
    elif glibc and glibc.group(1) == "2":
        glibc_minor = int(glibc.group(2))
    else:
        return []
    tags = []
    for minor in range(glibc_minor, 4, -1):
        tags.append(f"manylinux_2_{minor}_{arch}")
        legacy = {17: "manylinux2014", 12: "manylinux2010", 5: "manylinux1"}.get(minor)
        if legacy and (minor == 17 or arch in ("x86_64", "i686")):
            tags.append(f"{legacy}_{arch}")
    return tags


def runner_target(runners: list[DeploymentsRunner], engine_url: str) -> RunnerTarget:
    """The one Python runner to bundle for; refuses when discovery can't say what it is."""
    python = [runner for runner in runners if runner.language == "python"]
    if not python:
        raise BundleRefusedError(
            f"Can't bundle dependencies: the Arcade Engine at {engine_url} doesn't report its "
            "Python runner. Upgrade the Engine, or deploy without --bundle-dependencies."
        )
    if len(python) > 1:
        versions = ", ".join(f"Python {r.version} ({r.platform})" for r in python)
        raise BundleRefusedError(
            f"Can't bundle dependencies: the Arcade Engine reports more than one Python runner "
            f"({versions}), and a bundle can target only one."
        )
    runner = python[0]
    if not runner.architecture:
        raise BundleRefusedError(
            f"Can't bundle dependencies: the Arcade Engine at {engine_url} doesn't report its "
            "runner architecture. Upgrade the Engine, or deploy without --bundle-dependencies."
        )
    if runner.bundled_dependencies < MANIFEST_VERSION:
        raise BundleRefusedError(
            f"Can't bundle dependencies: the Arcade Engine at {engine_url} doesn't install "
            "bundled dependencies yet, so it would ignore them. Upgrade the Engine, or deploy "
            "without --bundle-dependencies."
        )
    arch = _WHEEL_ARCH.get(runner.architecture.lower())
    if arch is None:
        raise BundleRefusedError(
            f"Can't bundle dependencies: the runner's architecture {runner.architecture!r} "
            "isn't one this CLI knows (amd64 or arm64). Upgrade the CLI."
        )
    target = RunnerTarget(python=runner.version, platform=runner.platform, arch=arch)
    _ = target.uv_platform  # Refuses a platform uv can't target, before anything runs.
    return target


def bundle_mode(flag: str | None, configured: str | None) -> BundleMode:
    """The flag wins over the deploy config; neither means ``off``."""
    mode = (flag or configured or "off").lower()
    if mode not in BUNDLE_MODES:
        raise BundleRefusedError(
            f"--bundle-dependencies {flag!r} isn't a mode: use off, private or all."
        )
    return cast(BundleMode, mode)


# What the runner installs


@dataclass(frozen=True)
class Package:
    """A package the runner installs, as uv resolved it for the target."""

    name: str  # canonical
    version: str
    kind: Literal["registry", "vcs", "archive", "directory"]
    index: str | None = None
    wheels: tuple[Mapping[str, Any], ...] = ()
    sdist_url: str | None = None

    @property
    def from_pypi(self) -> bool:
        if self.index:
            return is_pypi(self.index)
        urls = [str(wheel.get("url", "")) for wheel in self.wheels]
        if self.sdist_url:
            urls.append(self.sdist_url)
        return bool(urls) and all(is_pypi(url) for url in urls)


def resolve_packages(
    project_dir: Path,
    protocol: Protocol,
    mode: BundleMode,
    target: RunnerTarget,
    *,
    local_versions: Mapping[str, str] | None,
    indexes: AuthorIndexes,
    run_uv: UvRunner,
) -> list[Package]:
    """Every package the runner installs for this project, with exact versions."""
    source = install_source(project_dir, protocol)
    if source is None:
        return []
    with tempfile.TemporaryDirectory(prefix="arcade-bundle-") as scratch:
        workdir = Path(scratch)
        if source == "uv.lock":
            packages = _locked_packages(run_uv, target)
            add_ons = _add_on_specs(project_dir, source)
            if add_ons:
                pins = {p.name: p.version for p in packages if p.kind == "registry"}
                extra = _compile(
                    project_dir,
                    run_uv,
                    target,
                    inputs=[_write(workdir / "add-ons.txt", add_ons)],
                    constraints={**(local_versions or {}), **pins},
                    workdir=workdir,
                    index_args=author_index_args(project_dir, source, [], indexes),
                )
                known = {p.name for p in packages}
                packages += [p for p in extra if p.name not in known]
            return packages

        inputs, bundle_args = _inputs(project_dir, source, workdir)
        extra_specs = _add_on_specs(project_dir, source)
        if mode == "all" and (protocol == "arcade" or source == "pyproject.toml"):
            # The runner builds the project itself, offline, with its build backend.
            extra_specs += _build_requires(project_dir)
        if extra_specs:
            inputs.append(_write(workdir / "extra.txt", extra_specs))
        return _compile(
            project_dir,
            run_uv,
            target,
            inputs=inputs,
            constraints=_constraints(project_dir, local_versions),
            workdir=workdir,
            index_args=[
                *bundle_args,
                *author_index_args(project_dir, source, bundle_args, indexes),
            ],
        )


def _locked_packages(run_uv: UvRunner, target: RunnerTarget) -> list[Package]:
    exported = run_uv(
        ["export", "--format", "pylock.toml", "--frozen", "--no-dev", "--no-emit-project",
         "--no-header"],
        "",
        _RESOLVE_TIMEOUT,
    )  # fmt: skip
    if exported.returncode != 0:
        raise BundleRefusedError(
            f"Can't bundle dependencies: exporting uv.lock failed: {_first_error(exported.stderr)}"
        )
    return _pylock_packages(exported.stdout, target)


def _compile(
    project_dir: Path,
    run_uv: UvRunner,
    target: RunnerTarget,
    *,
    inputs: list[str],
    constraints: Mapping[str, str],
    workdir: Path,
    index_args: list[str],
) -> list[Package]:
    args = ["pip", "compile", *inputs, "--format", "pylock.toml", "--no-header",
            "--python-version", target.python, "--python-platform", target.uv_platform,
            *index_args]  # fmt: skip
    if constraints:
        lines = [f"{name}=={version}" for name, version in sorted(constraints.items())]
        args += ["--constraint", _write(workdir / "constraints.txt", lines)]
    resolved = run_uv(args, "", _RESOLVE_TIMEOUT)
    if resolved.returncode != 0:
        raise BundleRefusedError(
            "Can't bundle dependencies: resolving them for the runner "
            f"({target.label}) failed: {_first_error(resolved.stderr)}"
        )
    return _pylock_packages(resolved.stdout, target)


def _pylock_packages(text: str, target: RunnerTarget) -> list[Package]:
    try:
        document = _loads_toml(text)
    except Exception as e:
        raise BundleRefusedError(
            f"Can't bundle dependencies: uv's lock output isn't readable: {e}"
        ) from e
    environment = target.marker_environment()
    packages = []
    for entry in document.get("packages") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        if not _applies(entry.get("marker"), environment):
            continue
        name = canonicalize_name(str(entry["name"]))
        version = str(entry.get("version") or "")
        if entry.get("vcs"):
            packages.append(Package(name, version, "vcs"))
        elif entry.get("archive"):
            packages.append(Package(name, version, "archive"))
        elif entry.get("directory"):
            packages.append(Package(name, version, "directory"))
        else:
            index = entry.get("index")
            wheels = tuple(w for w in entry.get("wheels") or [] if isinstance(w, dict))
            sdist = entry.get("sdist")
            sdist_url = str(sdist.get("url") or "") if isinstance(sdist, dict) else ""
            packages.append(
                Package(
                    name,
                    version,
                    "registry",
                    str(index) if index else None,
                    wheels,
                    sdist_url or None,
                )
            )
    return packages


def _applies(marker: Any, environment: dict[str, str]) -> bool:
    if not marker:
        return True
    try:
        parsed = Marker(str(marker))
    except InvalidMarker:
        return True
    lock_environment: dict[str, Any] = {
        **environment,
        "extras": frozenset(),
        "dependency_groups": frozenset(),
    }
    try:
        return parsed.evaluate(lock_environment, context="lock_file")
    except TypeError:  # packaging before 25 has no lock_file context
        pass
    except (UndefinedComparison, UndefinedEnvironmentName):
        return True
    try:
        return parsed.evaluate(environment)
    except (UndefinedComparison, UndefinedEnvironmentName):
        return True


def _inputs(project_dir: Path, source: str, workdir: Path) -> tuple[list[str], list[str]]:
    """uv's input files for a non-lock source, and the index options the bundle names."""
    if source == "requirements.txt":
        path = project_dir / "requirements.txt"
        return [str(path)], _index_options(path)
    if source == "pyproject.toml":
        # As a path, so [tool.uv.sources] apply.
        return [str(project_dir / "pyproject.toml")], []
    # fastmcp.json: its dependencies and requirements file.
    specs = declared_specs(project_dir, source)
    included = _fastmcp_requirements(project_dir)
    index_args = _index_options(included) if included is not None else []
    return [_write(workdir / "fastmcp.txt", specs)], index_args


def _add_on_specs(project_dir: Path, source: str) -> list[str]:
    """What the runner installs from fastmcp.json on top of the main install."""
    if source == "fastmcp.json" or not (project_dir / "fastmcp.json").is_file():
        return []
    return declared_specs(project_dir, "fastmcp.json")


def _build_requires(project_dir: Path) -> list[str]:
    try:
        pyproject = load_toml(project_dir / "pyproject.toml")
    except Exception:
        return []
    requires = (pyproject.get("build-system") or {}).get("requires")
    if requires is None:
        # pip's default when a pyproject.toml names no backend.
        return ["setuptools>=40.8.0"]
    return [str(r) for r in requires if isinstance(r, str)]


def _fastmcp_requirements(project_dir: Path) -> Path | None:
    try:
        document = json.loads((project_dir / "fastmcp.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    requirements = (document.get("environment") or {}).get("requirements")
    return project_dir / requirements if isinstance(requirements, str) else None


def _constraints(project_dir: Path, local_versions: Mapping[str, str] | None) -> dict[str, str]:
    """The local environment's versions, leaving out the project itself."""
    if not local_versions:
        return {}
    own = ""
    with contextlib.suppress(Exception):
        own = canonicalize_name(str(load_toml(project_dir / "pyproject.toml")["project"]["name"]))
    return {name: version for name, version in local_versions.items() if name != own}


def _write(path: Path, lines: list[str]) -> str:
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return str(path)


def _loads_toml(text: str) -> dict[str, Any]:
    if sys.version_info >= (3, 11):
        import tomllib

        return tomllib.loads(text)
    import toml

    return dict(toml.loads(text))


# Choosing and downloading wheels


@dataclass(frozen=True)
class BundledWheel:
    name: str
    version: str
    file: str
    sha256: str
    size: int
    path: Path
    source: str  # where it came from, for the deploy output
    private: bool  # from an index other than public PyPI


@dataclass
class BundlePlan:
    """What bundling packs: the wheels, the manifest, and the files it rewrites."""

    mode: BundleMode
    target: RunnerTarget
    wheels: list[BundledWheel] = field(default_factory=list)
    left_for_runner: int = 0
    created_by: str = ""

    @property
    def wheel_bytes(self) -> int:
        return sum(wheel.size for wheel in self.wheels)

    def manifest(self) -> dict[str, Any]:
        manifest: dict[str, Any] = {
            "version": MANIFEST_VERSION,
            "mode": self.mode,
            "target": self.target.manifest(),
            "wheels": [
                {
                    "name": w.name,
                    "version": w.version,
                    "file": w.file,
                    "sha256": w.sha256,
                    "private": w.private,
                }
                for w in sorted(self.wheels, key=lambda w: w.name)
            ],
        }
        if self.created_by:
            manifest["created_by"] = self.created_by
        return manifest

    def manifest_json(self) -> str:
        return json.dumps(self.manifest(), indent=2) + "\n"

    def files(self) -> dict[str, Path | bytes]:
        """The bundle members bundling adds, by their path in the project."""
        files: dict[str, Path | bytes] = {f"{WHEELS_DIR}/{w.file}": w.path for w in self.wheels}
        files[MANIFEST_PATH] = self.manifest_json().encode()
        return files


class DownloadError(Exception):
    pass


# Downloads ``url`` to ``dest`` with the given basic-auth credentials, if any.
Downloader = Callable[[str, Path, "tuple[str, str] | None"], None]


def plan_bundle(
    packages: list[Package],
    mode: BundleMode,
    target: RunnerTarget,
    *,
    workdir: Path,
    local_versions: Mapping[str, str] | None,
    indexes: AuthorIndexes,
    download: Downloader,
    run_uv: UvRunner | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    created_by: str = "",
) -> BundlePlan:
    """Choose, download and check the wheels to bundle; refuse what can't be bundled."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    selected, unbundleable, left = _select(packages, mode)
    if unbundleable:
        names = ", ".join(f"{p.name} {p.version}".strip() for p in unbundleable)
        raise BundleRefusedError(
            f"Can't bundle {names}: they come from a Git repository or a direct URL, not an "
            'index, and bundle_dependencies = "all" bundles only wheels from an index. Publish '
            'them to an index, or use bundle_dependencies = "private".'
        )

    tags = target.tags()
    rank = {tag: i for i, tag in enumerate(tags)}
    chosen: list[tuple[Package, Mapping[str, Any], str]] = []
    missing: list[Package] = []
    for package in selected:
        best = _best_wheel(package, rank)
        if best is None:
            missing.append(package)
        else:
            chosen.append((package, *best))
    if missing:
        raise BundleRefusedError(_missing_wheels_message(missing, target))
    _refuse_drift([p for p, _, _ in chosen], local_versions)

    def fetch(item: tuple[Package, Mapping[str, Any], str]) -> BundledWheel:
        package, wheel, file = item
        url = str(wheel["url"])
        dest = workdir / file
        try:
            if urlsplit(url).scheme == "file":
                _copy_local(url, dest)
            else:
                download(url, dest, credentials_for(url, package.index, indexes, env, home, run_uv))
        except LocalWheelError as e:
            raise BundleRefusedError(
                f"Can't bundle {package.name} {package.version}: copying {e} failed."
            ) from e
        except DownloadError as e:
            raise BundleRefusedError(
                f"Can't bundle {package.name} {package.version}: downloading "
                f"{strip_userinfo(url)} failed: {e}. Check that your uv or pip config has "
                "credentials for that index (UV_INDEX_<NAME>_USERNAME and _PASSWORD, or .netrc)."
            ) from e
        digest = _sha256(dest)
        expected = (
            (wheel.get("hashes") or {}) if isinstance(wheel.get("hashes"), dict) else {}
        ).get("sha256")
        if expected and expected.lower() != digest:
            raise BundleRefusedError(
                f"Can't bundle {package.name} {package.version}: {file} doesn't match the "
                f"sha256 its index published (expected {expected}, got {digest})."
            )
        return BundledWheel(
            name=package.name,
            version=package.version,
            file=file,
            sha256=digest,
            size=dest.stat().st_size,
            path=dest,
            source=_source_label(package, url, indexes),
            private=not package.from_pypi,
        )

    with ThreadPoolExecutor(max_workers=_DOWNLOAD_WORKERS) as pool:
        wheels = list(pool.map(fetch, chosen))
    check_wheel_tags(wheels, target)
    return BundlePlan(
        mode=mode, target=target, wheels=wheels, left_for_runner=len(left), created_by=created_by
    )


def _select(
    packages: list[Package], mode: BundleMode
) -> tuple[list[Package], list[Package], list[Package]]:
    """What to bundle, what can't be bundled, and what's left for the runner."""
    selected: list[Package] = []
    unbundleable: list[Package] = []
    left: list[Package] = []
    for package in packages:
        if package.kind == "directory":
            continue  # In the bundle already.
        if package.kind != "registry":
            (unbundleable if mode == "all" else left).append(package)
        elif mode == "all" or not package.from_pypi:
            selected.append(package)
        else:
            left.append(package)
    return selected, unbundleable, left


def _best_wheel(package: Package, rank: Mapping[Tag, int]) -> tuple[Mapping[str, Any], str] | None:
    best: tuple[int, Mapping[str, Any], str] | None = None
    for wheel in package.wheels:
        url = str(wheel.get("url") or "")
        file = str(wheel.get("name") or unquote(url.rsplit("/", 1)[-1].split("#", 1)[0]))
        try:
            _, _, _, tags = parse_wheel_filename(file)
        except InvalidWheelFilename:
            continue
        score = min((rank[tag] for tag in tags if tag in rank), default=None)
        if score is not None and (best is None or score < best[0]):
            best = (score, wheel, file)
    return None if best is None else (best[1], best[2])


def _missing_wheels_message(missing: list[Package], target: RunnerTarget) -> str:
    lines = []
    for package in missing:
        hint = HINTS.get(package.name)
        fix = f"use {hint} instead" if hint else "publish a wheel for it to your index"
        lines.append(f"  {package.name} {package.version}: {fix}")
    return (
        f"Can't bundle these packages: they have no wheel for the runner ({target.label}), "
        "and bundling uploads wheels only:\n" + "\n".join(lines) + "\n"
        'Fix them, or set bundle_dependencies = "off".'
    )


def _refuse_drift(packages: list[Package], local_versions: Mapping[str, str] | None) -> None:
    if not local_versions:
        return
    drift = []
    for package in packages:
        local = local_versions.get(package.name)
        if local is not None and not _same_version(local, package.version):
            drift.append(f"  {package.name}: bundled {package.version}, local run {local}")
    if drift:
        raise BundleRefusedError(
            "These bundled versions differ from what the server just ran with locally:\n"
            + "\n".join(drift)
            + "\nSync your environment with the lock or requirements (for example `uv sync`) "
            "and deploy again."
        )


def _same_version(a: str, b: str) -> bool:
    try:
        return Version(a) == Version(b)
    except InvalidVersion:
        return a == b


def check_wheel_tags(wheels: list[BundledWheel], target: RunnerTarget) -> None:
    """Refuse any wheel the runner can't install, naming it."""
    accepted = set(target.tags())
    wrong = []
    for wheel in wheels:
        try:
            _, _, _, tags = parse_wheel_filename(wheel.file)
        except InvalidWheelFilename:
            wrong.append(wheel.file)
            continue
        if not tags & accepted:
            wrong.append(wheel.file)
    if wrong:
        raise BundleRefusedError(
            f"These wheels aren't built for the runner ({target.label}): {', '.join(wrong)}."
        )


def _source_label(package: Package, url: str, indexes: AuthorIndexes) -> str:
    if package.from_pypi:
        return "PyPI"
    if urlsplit(url).scheme == "file":
        return "local"
    index = indexes.index_for(package.index or url)
    if index is not None and index.name:
        return index.name
    return (strip_userinfo(package.index or url).split("://", 1)[-1]).split("/", 1)[0]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def credentials_for(
    url: str,
    index_url: str | None,
    indexes: AuthorIndexes,
    env: Mapping[str, str],
    home: Path,
    run_uv: UvRunner | None,
) -> tuple[str, str] | None:
    """The deployer's credentials for downloading ``url``, as uv would find them.

    Only for a URL on the same origin as a configured index, so a credential never goes to
    another host: the index URL's own userinfo, then ``UV_INDEX_<NAME>_USERNAME`` and
    ``_PASSWORD``, then .netrc, then uv's credential store (``uv auth``).
    """
    if index_url and not _same_origin(url, index_url):
        index_url = None
    index = indexes.index_for(index_url) if index_url is not None else None
    if index is None:
        index = indexes.index_for(url)
    if index is not None and not _same_origin(url, index.url):
        index = None
    username: str | None = None
    if index is not None:
        # As uv does: a user name and password from the URL, each filled in from
        # UV_INDEX_<NAME>_USERNAME and _PASSWORD when the URL leaves it out.
        from_url = userinfo(index.url) or ("", "")
        from_env = (env_credentials(index.name, env) if index.name else None) or ("", "")
        username = from_url[0] or from_env[0] or None
        password = from_url[1] or from_env[1]
        if password:
            return username or "", password
    if index is None and index_url is None and is_pypi(url):
        return None
    found = netrc_credentials(url, env, home)
    if found is not None:
        return found
    service = index.public_url if index is not None else index_url
    if service and run_uv is not None:
        # uv's credential store keeps a token under ``__token__`` unless a user name is given.
        args = ["auth", "token", service, *(["--username", username] if username else [])]
        token = run_uv(args, "", 30)
        if token.returncode == 0 and token.stdout.strip():
            return username or "__token__", token.stdout.strip()
    # A token in the user name, with no password: send it as it was configured.
    return (username, "") if username else None


class LocalWheelError(Exception):
    """A ``file:`` wheel that couldn't be read; its message is the path."""


def _copy_local(url: str, dest: Path) -> None:
    path = Path(url2pathname(urlsplit(url).path))
    try:
        shutil.copyfile(path, dest)
    except OSError as e:
        raise LocalWheelError(str(path)) from e


def _same_origin(a: str, b: str) -> bool:
    pa, pb = urlsplit(a), urlsplit(b)
    return (pa.scheme.lower(), (pa.hostname or "").lower(), pa.port) == (
        pb.scheme.lower(),
        (pb.hostname or "").lower(),
        pb.port,
    )


def http_download(url: str, dest: Path, credentials: tuple[str, str] | None) -> None:
    """Download ``url`` to ``dest``; the default ``Downloader``."""
    import httpx

    auth = httpx.BasicAuth(*credentials) if credentials else None
    try:
        with (
            httpx.Client(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True) as client,
            client.stream("GET", strip_userinfo(url), auth=auth) as response,
        ):
            if response.status_code != 200:
                raise DownloadError(f"HTTP {response.status_code}")
            with dest.open("wb") as f:
                for chunk in response.iter_bytes():
                    f.write(chunk)
    except httpx.HTTPError as e:
        raise DownloadError(str(e) or type(e).__name__) from e


# The packed copy of the project


def packed_overrides(project_dir: Path, mode: BundleMode) -> dict[Path, str]:
    """The packed text of files bundling rewrites, keyed by resolved path.

    pyproject.toml's ``[tool.uv]`` and the project's uv.toml lose their indexes
    (``index``, ``index-url``, ``extra-index-url``, ``find-links``, also under ``pip``)
    and the ``sources`` entries that use those indexes. requirements files lose their index
    options (``--index-url``, ``--extra-index-url``, ``--find-links``, ``--no-index``): the
    runner sets its own.
    """
    if mode == "off":
        return {}
    overrides: dict[Path, str] = {}
    for name, prefix in (("pyproject.toml", "tool.uv"), ("uv.toml", "")):
        path = (project_dir / name).resolve()
        if path.is_file():
            text = path.read_text(encoding="utf-8-sig")
            stripped = strip_uv_indexes(text, prefix=prefix, file=name)
            if stripped != text:
                overrides[path] = stripped
    for path in requirements_files(project_dir):
        text = path.read_text(encoding="utf-8-sig")
        stripped = strip_index_options(text)
        if stripped != text:
            overrides[path] = stripped
    return overrides


def strip_index_options(text: str) -> str:
    """``text`` without its index options, each blanked across its continuation lines."""
    lines: list[str] = []
    logical: list[str] = []
    for line in text.splitlines(keepends=True):
        logical.append(line)
        # As pip reads it: a line with a comment doesn't continue.
        if re.search(r"\\\r?\n?$", line) and not re.search(r"(^|\s)#", line):
            continue
        joined = re.sub(r"\\\r?\n", " ", "".join(logical))
        bare = re.sub(r"(^|\s)#.*", "", joined).strip()
        lines += ["\n"] * len(logical) if INDEX_OPTION.match(bare) else logical
        logical = []
    return "".join(lines + logical)


_HEADER = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$")
# uv settings that name an index, at the top of the uv settings or under ``pip``.
_INDEX_KEYS = ("index-url", "extra-index-url", "find-links")


def strip_uv_indexes(text: str, *, prefix: str = "tool.uv", file: str = "pyproject.toml") -> str:
    """uv settings without their indexes, and without the sources that use them.

    ``prefix`` is where the uv settings sit: ``tool.uv`` in pyproject.toml, the top level
    in uv.toml. Handles ``[[index]]`` tables, an ``index = [...]`` key, the
    ``index-url``, ``extra-index-url`` and ``find-links`` keys (also under ``pip``), and
    ``sources`` entries written as a key or as their own table. Refuses when anything is
    left that it couldn't remove, rather than pack it.
    """
    try:
        document = _loads_toml(text)
    except Exception:
        return text
    settings = _settings(document, prefix)
    if not _names_an_index(settings):
        return text
    names = {
        str(entry.get("name"))
        for entry in settings.get("index") or []
        if isinstance(entry, dict) and entry.get("name")
    }
    using = {
        canonicalize_name(str(package))
        for package, spec in (settings.get("sources") or {}).items()
        if _source_uses(spec, names)
    }
    root = prefix
    pip = f"{prefix}.pip" if prefix else "pip"
    index_table = f"{prefix}.index" if prefix else "index"
    sources = f"{prefix}.sources" if prefix else "sources"

    out: list[str] = []
    table = ""
    skipping_table = False
    skipping_value = 0
    for line in text.splitlines(keepends=True):
        if skipping_value:
            skipping_value += _depth(line)
            continue
        header = _HEADER.match(line)
        if header and not line.lstrip().startswith(("'", '"')):
            table = header.group(1).replace(" ", "")
            is_array = line.lstrip().startswith("[[")
            skipping_table = (is_array and table == index_table) or (
                table.startswith(f"{sources}.")
                and canonicalize_name(table.removeprefix(f"{sources}.").strip("\"'")) in using
            )
            if skipping_table:
                continue
        elif skipping_table:
            continue
        key = re.match(r"^\s*([A-Za-z0-9_.\"'-]+)\s*=", line)
        if key and not header:
            name = key.group(1).strip("\"'")
            drop = (
                (table == root and name in ("index", *_INDEX_KEYS))
                or (table == pip and name in _INDEX_KEYS)
                or (table == sources and canonicalize_name(name) in using)
            )
            if drop:
                skipping_value = _depth(line)
                continue
        out.append(line)
    stripped = "".join(out)

    try:
        after = _settings(_loads_toml(stripped), prefix)
    except Exception as e:
        raise ProjectCheckError(
            f"{file}: removing the uv index config from the packed copy failed ({e}). Move "
            "it to your user uv config, and deploy again."
        ) from e
    left = [
        package
        for package, spec in (after.get("sources") or {}).items()
        if _source_uses(spec, names)
    ]
    if _names_an_index(after) or left:
        raise ProjectCheckError(
            f"{file}: couldn't remove the uv index config from the packed copy "
            f"({', '.join(left) or 'index settings'}). Write each index as its own [[index]] "
            'table, one `name = { index = "..." }` line per sources entry, and each setting '
            "on its own line, or move the index config to your user uv config."
        )
    return stripped


def _settings(document: dict[str, Any], prefix: str) -> dict[str, Any]:
    settings: Any = document
    for part in prefix.split(".") if prefix else []:
        settings = settings.get(part, {}) if isinstance(settings, dict) else {}
    return settings if isinstance(settings, dict) else {}


def _names_an_index(settings: dict[str, Any]) -> bool:
    pip: dict[str, Any] = settings["pip"] if isinstance(settings.get("pip"), dict) else {}
    return bool(
        settings.get("index")
        or any(settings.get(key) for key in _INDEX_KEYS)
        or any(pip.get(key) for key in _INDEX_KEYS)
    )


def _depth(line: str) -> int:
    """How many brackets and braces ``line`` leaves open (strings aside, roughly)."""
    code = re.sub(r"\"(?:\\.|[^\"\\])*\"|'[^']*'|#.*", "", line)
    return code.count("[") + code.count("{") - code.count("]") - code.count("}")


def _source_uses(spec: Any, names: set[str]) -> bool:
    specs = spec if isinstance(spec, list) else [spec]
    return any(isinstance(s, dict) and s.get("index") in names for s in specs)


# The local run's versions


_VERSIONS_SCRIPT = """
import importlib.metadata as m, json
print(json.dumps({d.metadata["Name"]: d.version for d in m.distributions() if d.metadata["Name"]}))
"""


def local_versions(python: Path | None) -> dict[str, str] | None:
    """The distributions installed in the project's interpreter, by canonical name."""
    if python is None:
        return None
    try:
        result = subprocess.run(
            [str(python), "-c", _VERSIONS_SCRIPT],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        versions = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        versions = None
    if not isinstance(versions, dict):
        raise BundleRefusedError(
            f"Can't bundle dependencies: listing the packages installed in {python} failed, so "
            "the bundle can't be compared with what the server ran with locally. Check that "
            "the interpreter runs, and deploy again."
        )
    return {canonicalize_name(str(k)): str(v) for k, v in versions.items()}


# The bundle's size


def refuse_oversized(total_bytes: int, upload_bytes: int, plan: BundlePlan) -> None:
    """Refuse a bundle over either of the Engine's caps, naming the largest wheels."""
    if total_bytes > MAX_BUNDLE_BYTES:
        what = f"{_mb(total_bytes)} uncompressed, over the {MAX_BUNDLE_BYTES // 2**20} MiB cap"
    elif upload_bytes > MAX_UPLOAD_BYTES:
        what = (
            f"{_mb(upload_bytes)} compressed, over the {MAX_UPLOAD_BYTES // 2**20} MiB upload "
            "cap (wheels are compressed already, so they count at about their full size)"
        )
    else:
        return
    largest = sorted(plan.wheels, key=lambda w: w.size, reverse=True)[:_LARGEST_LISTED]
    listed = ", ".join(f"{w.name} {w.version} ({_mb(w.size)})" for w in largest)
    raise BundleRefusedError(
        f"The bundle is {what}. The largest wheels: {listed}. Bundle only private packages "
        'with bundle_dependencies = "private", or drop large dependencies.'
    )


def _mb(size: int) -> str:
    if size < 1_000_000:
        return f"{size / 1000:.0f} KB"
    return f"{size / 1_000_000:.1f} MB"


def describe(plan: BundlePlan, total_bytes: int | None = None) -> list[str]:
    """The deploy output for what was bundled."""
    lines = [f"Bundling dependencies ({plan.mode}) for runner target {plan.target.label}"]
    width = max((len(f"{w.name} {w.version}") for w in plan.wheels), default=0)
    source_width = max((len(w.source) for w in plan.wheels), default=0)
    for wheel in sorted(plan.wheels, key=lambda w: w.name):
        lines.append(
            f"  {f'{wheel.name} {wheel.version}':<{width}}    {wheel.source:<{source_width}}    "
            f"{_mb(wheel.size):>8}   {wheel.file}"
        )
    if not plan.wheels:
        lines.append("  No packages need bundling: every dependency comes from PyPI")
    if plan.left_for_runner:
        lines.append(f"  {plan.left_for_runner} other packages install from PyPI on the runner")
    if total_bytes is not None:
        lines.append(
            f"Bundle: {_mb(plan.wheel_bytes)} of wheels, {_mb(total_bytes)} total "
            f"(caps: {MAX_BUNDLE_BYTES // 2**20} MiB unpacked, "
            f"{MAX_UPLOAD_BYTES // 2**20} MiB upload)"
        )
    return lines


# Running it from a deploy


@dataclass
class Bundling:
    """Bundling as one deploy asked for it, settled before the server runs locally."""

    mode: BundleMode
    target: RunnerTarget | None = None
    overrides: dict[Path, str] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    def build(
        self,
        project_dir: Path,
        protocol: Protocol,
        *,
        python: Path | None,
        workdir: Path,
        run_uv: UvRunner | None = None,
        download: Downloader = http_download,
    ) -> BundlePlan | None:
        """Resolve, download and check the wheels; ``None`` when bundling is off."""
        if self.target is None:
            return None
        if run_uv is None:
            uv = find_uv()
            if uv is None:
                raise BundleRefusedError(
                    "Can't bundle dependencies: uv isn't installed. Install it (`pip install uv`, "
                    "or see https://docs.astral.sh/uv/) and deploy again."
                )
            run_uv = _subprocess_runner(uv, project_dir)
        indexes = load_author_indexes(project_dir)
        versions = local_versions(python)
        packages = resolve_packages(
            project_dir,
            protocol,
            self.mode,
            self.target,
            local_versions=versions,
            indexes=indexes,
            run_uv=run_uv,
        )
        return plan_bundle(
            packages,
            self.mode,
            self.target,
            workdir=workdir,
            local_versions=versions,
            indexes=indexes,
            download=download,
            run_uv=run_uv,
            created_by=_created_by(),
        )


def prepare_bundling(
    project_dir: Path,
    protocol: Protocol,
    *,
    flag: str | None,
    configured: str | None,
    runners: list[DeploymentsRunner],
    engine_url: str,
    keep_index_config: bool = False,
) -> Bundling:
    """Settle the mode, the target and the packed copies of the files bundling rewrites.

    ``keep_index_config`` packs the index settings as written: the runner then uses them,
    so it must be able to reach every index they name.
    """
    mode = bundle_mode(flag, configured)
    target = runner_target(runners, engine_url) if mode != "off" else None
    overrides = {} if keep_index_config else packed_overrides(project_dir, mode)
    return Bundling(mode=mode, target=target, overrides=overrides)


def _created_by() -> str:
    try:
        from importlib.metadata import version

        return f"arcade-mcp {version('arcade-mcp')}"
    except Exception:
        return "arcade-mcp"
