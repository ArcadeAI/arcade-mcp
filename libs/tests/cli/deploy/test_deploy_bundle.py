"""Bundling a server's dependencies as wheels for the runner."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from arcade_cli import deploy_bundle
from arcade_cli.context import DeploymentsDiscovery, DeploymentsRunner
from arcade_cli.deploy import create_mcp_bundle
from arcade_cli.deploy_bundle import (
    BundledWheel,
    BundlePlan,
    BundleRefusedError,
    Bundling,
    RunnerTarget,
    bundle_mode,
    check_wheel_tags,
    local_versions,
    prepare_bundling,
    runner_target,
    strip_index_options,
    strip_uv_indexes,
)
from arcade_cli.deploy_checks import ProjectCheckError
from arcade_cli.deploy_config import DeployConfigError, load_deploy_config
from arcade_cli.deploy_mcp import pack_with_bundling

ENGINE = "https://engine.test"
ACME = "https://pypi.acme.test/simple"
PYPI = "https://pypi.org/simple"
X86 = RunnerTarget(python="3.12", platform="manylinux_2_41", arch="x86_64")


def runner(**overrides: Any) -> DeploymentsRunner:
    fields: dict[str, Any] = {
        "language": "python",
        "version": "3.12",
        "platform": "manylinux_2_41",
        "architecture": "amd64",
        "bundled_dependencies": 1,
    }
    return DeploymentsRunner(**{**fields, **overrides})


def write(project: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return project


def content(file: str) -> bytes:
    return f"wheel {file}".encode()


def sha(file: str) -> str:
    return hashlib.sha256(content(file)).hexdigest()


@dataclass
class Pkg:
    name: str
    version: str
    index: str | None = PYPI
    wheels: list[str] = field(default_factory=list)
    marker: str | None = None
    vcs: bool = False

    def toml(self) -> str:
        lines = ["[[packages]]", f'name = "{self.name}"', f'version = "{self.version}"']
        if self.marker:
            lines.append(f'marker = "{self.marker}"')
        if self.vcs:
            lines.append(
                'vcs = { type = "git", url = "https://github.com/acme/x", commit-id = "abc" }'
            )
            return "\n".join(lines) + "\n"
        if self.index:
            lines.append(f'index = "{self.index}"')
        base = (
            "https://files.pythonhosted.org/packages/xx"
            if self.index == PYPI
            else f"{self.index}/{self.name}"
        )
        wheels = ", ".join(
            f'{{ url = "{base}/{w}", size = {len(content(w))}, hashes = {{ sha256 = "{sha(w)}" }} }}'
            for w in self.wheels
        )
        lines.append(f"wheels = [{wheels}]")
        return "\n".join(lines) + "\n"


def pylock(*packages: Pkg) -> str:
    return 'lock-version = "1.0"\ncreated-by = "uv"\n\n' + "\n".join(p.toml() for p in packages)


@dataclass
class FakeUv:
    """``uv export`` returns ``export``; ``uv pip compile`` returns ``compile``."""

    export: str = ""
    compile: str = ""
    calls: list[list[str]] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    # The requirement lines of the scratch input files uv was given, read during the call.
    inputs: list[str] = field(default_factory=list)

    def __call__(
        self, args: list[str], stdin: str, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if "--constraint" in args:
            self.constraints = Path(args[args.index("--constraint") + 1]).read_text().splitlines()
        if args[:2] == ["pip", "compile"]:
            for arg in args[2:]:
                if arg.startswith("-"):
                    break
                if arg.endswith(".txt") and "arcade-bundle-" in arg:
                    self.inputs += Path(arg).read_text().splitlines()
        if args[0] == "export":
            return subprocess.CompletedProcess(args, 0, self.export, "")
        if args[:2] == ["pip", "compile"]:
            return subprocess.CompletedProcess(args, 0, self.compile, "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected")


@dataclass
class FakeDownloads:
    calls: list[tuple[str, tuple[str, str] | None]] = field(default_factory=list)

    def __call__(self, url: str, dest: Path, credentials: tuple[str, str] | None) -> None:
        self.calls.append((url, credentials))
        dest.write_bytes(content(url.rsplit("/", 1)[-1]))


UV_LOCK_PROJECT = {
    "pyproject.toml": (
        '[project]\nname = "srv"\nversion = "0.1.0"\n'
        'dependencies = ["acme-billing==2.3.1", "httpx", "fastmcp"]\n\n'
        "[[tool.uv.index]]\n"
        'name = "acme"\n'
        f'url = "{ACME}"\n'
        "explicit = true\n\n"
        "[tool.uv.sources]\n"
        'acme-billing = { index = "acme" }\n'
        'other = { git = "https://github.com/acme/other" }\n'
    ),
    "uv.lock": "version = 1\n",
    "server.py": "print('hi')\n",
}

LOCKED = pylock(
    Pkg("acme-billing", "2.3.1", ACME, ["acme_billing-2.3.1-py3-none-any.whl"]),
    Pkg(
        "acme-geo",
        "0.9.0",
        ACME,
        [
            "acme_geo-0.9.0-cp312-cp312-macosx_11_0_arm64.whl",
            "acme_geo-0.9.0-cp312-cp312-manylinux_2_28_x86_64.whl",
            "acme_geo-0.9.0-cp312-cp312-manylinux_2_28_aarch64.whl",
        ],
    ),
    Pkg("httpx", "0.28.1", PYPI, ["httpx-0.28.1-py3-none-any.whl"]),
    Pkg("fastmcp", "3.4.1", PYPI, ["fastmcp-3.4.1-py3-none-any.whl"]),
    Pkg(
        "pywin32",
        "311",
        PYPI,
        ["pywin32-311-cp312-cp312-win_amd64.whl"],
        marker="sys_platform == 'win32'",
    ),
)


def bundle(
    project: Path,
    mode: str,
    uv: FakeUv,
    *,
    target_runner: DeploymentsRunner | None = None,
    downloads: FakeDownloads | None = None,
    local: dict[str, str] | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> BundlePlan:
    """Resolve and download as a deploy would, with fakes for uv and the network."""
    monkeypatch.setattr(deploy_bundle, "local_versions", lambda python: local)
    bundling = Bundling(mode=mode, target=runner_target([target_runner or runner()], ENGINE))
    workdir = project.parent / "wheels"
    workdir.mkdir(exist_ok=True)
    plan = bundling.build(
        project,
        "mcp",
        python=None,
        workdir=workdir,
        run_uv=uv,
        download=downloads or FakeDownloads(),
    )
    assert plan is not None
    return plan


def names(plan: BundlePlan) -> set[str]:
    return {wheel.name for wheel in plan.wheels}


def members(archive: str) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(archive)), mode="r:gz") as tar:
        return {
            m.name: tar.extractfile(m).read()  # type: ignore[union-attr]
            for m in tar.getmembers()
            if m.isfile()
        }


def deploy(
    project: Path,
    mode: str | None,
    uv: FakeUv,
    *,
    target_runner: DeploymentsRunner | None = None,
    downloads: FakeDownloads | None = None,
    configured: str | None = None,
    local: dict[str, str] | None = None,
    keep_index_config: bool = False,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, bytes]:
    """Pack ``project`` as an MCP deploy would, with fakes for uv and the network."""
    monkeypatch.setattr(deploy_bundle, "local_versions", lambda python: local)
    bundling = prepare_bundling(
        project,
        "mcp",
        flag=mode,
        configured=configured,
        runners=[target_runner or runner()],
        engine_url=ENGINE,
        keep_index_config=keep_index_config,
    )
    downloads = downloads or FakeDownloads()
    original = Bundling.build

    def build(self: Bundling, *args: Any, **kwargs: Any) -> Any:
        return original(self, *args, **{**kwargs, "run_uv": uv, "download": downloads})

    monkeypatch.setattr(Bundling, "build", build)
    archive = pack_with_bundling(
        bundling, project, "mcp", lambda **packed: create_mcp_bundle(project, None, **packed)
    )
    return members(archive)


def manifest(files: dict[str, bytes]) -> dict[str, Any]:
    return json.loads(files["srv/vendor/wheels/manifest.json"])


class TestOff:
    def test_off_resolves_and_downloads_nothing(self, tmp_path: Path) -> None:
        uv = FakeUv(export=LOCKED)

        plan = Bundling(mode="off").build(tmp_path, "mcp", python=None, workdir=tmp_path, run_uv=uv)

        assert plan is None
        assert uv.calls == []


class TestPrivate:
    def test_only_private_packages_are_downloaded_and_checked_against_their_hashes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        downloads = FakeDownloads()

        plan = bundle(
            project, "private", FakeUv(export=LOCKED), downloads=downloads, monkeypatch=monkeypatch
        )

        assert {(w.name, w.version, w.file, w.sha256) for w in plan.wheels} == {
            ("acme-billing", "2.3.1", "acme_billing-2.3.1-py3-none-any.whl",
             sha("acme_billing-2.3.1-py3-none-any.whl")),
            ("acme-geo", "0.9.0", "acme_geo-0.9.0-cp312-cp312-manylinux_2_28_x86_64.whl",
             sha("acme_geo-0.9.0-cp312-cp312-manylinux_2_28_x86_64.whl")),
        }  # fmt: skip
        assert all(w.path.read_bytes() == content(w.file) for w in plan.wheels)
        assert {w.source for w in plan.wheels} == {"acme"}
        assert plan.left_for_runner == 2  # httpx and fastmcp; pywin32 isn't for Linux.
        assert len(downloads.calls) == 2

    def test_a_pypi_package_that_ships_only_an_sdist_is_left_for_the_runner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", {"requirements.txt": "docopt==0.6.2\n", "server.py": ""})
        uv = FakeUv(
            compile=(
                'lock-version = "1.0"\n[[packages]]\nname = "docopt"\nversion = "0.6.2"\n'
                'sdist = { url = "https://files.pythonhosted.org/packages/a2/docopt-0.6.2.tar.gz" }\n'
            )
        )

        plan = bundle(project, "private", uv, monkeypatch=monkeypatch)

        assert plan.wheels == []
        assert plan.left_for_runner == 1

    def test_a_local_version_wheel_is_bundled_under_its_decoded_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", {"requirements.txt": "torch==2.7.0+cpu\n", "server.py": ""})
        url = (
            "https://download.pytorch.org/whl/cpu/"
            "torch-2.7.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl"
        )
        uv = FakeUv(
            compile=(
                'lock-version = "1.0"\n[[packages]]\nname = "torch"\nversion = "2.7.0+cpu"\n'
                f'index = "https://download.pytorch.org/whl/cpu"\nwheels = [{{ url = "{url}" }}]\n'
            )
        )
        downloads = FakeDownloads()

        plan = bundle(project, "private", uv, downloads=downloads, monkeypatch=monkeypatch)

        assert [w.file for w in plan.wheels] == [
            "torch-2.7.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl"
        ]
        assert [u for u, _ in downloads.calls] == [url]

    def test_a_wheel_from_a_local_find_links_directory_is_copied_from_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", {"requirements.txt": "acme-local==1.0\n", "server.py": ""})
        local = write(tmp_path / "links", {"acme_local-1.0-py3-none-any.whl": "local wheel"})
        wheel = local / "acme_local-1.0-py3-none-any.whl"
        uv = FakeUv(
            compile=(
                'lock-version = "1.0"\n[[packages]]\nname = "acme-local"\nversion = "1.0"\n'
                f'wheels = [{{ url = "{wheel.as_uri()}" }}]\n'
            )
        )
        downloads = FakeDownloads()

        plan = bundle(project, "private", uv, downloads=downloads, monkeypatch=monkeypatch)

        assert downloads.calls == []
        assert [w.path.read_text() for w in plan.wheels] == ["local wheel"]

    def test_git_dependencies_are_left_for_the_runner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        locked = pylock(
            Pkg("acme-billing", "2.3.1", ACME, ["acme_billing-2.3.1-py3-none-any.whl"]),
            Pkg("other", "1.0", vcs=True),
        )

        plan = bundle(project, "private", FakeUv(export=locked), monkeypatch=monkeypatch)

        assert names(plan) == {"acme-billing"}
        assert plan.left_for_runner == 1

    def test_requirements_index_options_are_passed_to_uv(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(
            tmp_path / "srv",
            {"requirements.txt": f"--index-url {ACME}\nacme-billing==2.3.1\n", "server.py": ""},
        )
        resolved = pylock(
            Pkg("acme-billing", "2.3.1", None, ["acme_billing-2.3.1-py3-none-any.whl"])
        )
        resolved = resolved.replace(
            "https://files.pythonhosted.org/packages/xx", f"{ACME}/acme-billing"
        )
        uv = FakeUv(compile=resolved)

        plan = bundle(project, "private", uv, monkeypatch=monkeypatch)

        assert names(plan) == {"acme-billing"}
        compile_args = uv.calls[0]
        assert compile_args[compile_args.index("--index-url") + 1] == ACME


class TestAll:
    def test_every_dependency_and_the_fastmcp_add_ons_are_bundled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(
            tmp_path / "srv",
            {
                **UV_LOCK_PROJECT,
                "fastmcp.json": '{"environment": {"dependencies": ["fastmcp-extras"]}}',
            },
        )
        add_ons = pylock(
            Pkg("fastmcp-extras", "1.0.0", PYPI, ["fastmcp_extras-1.0.0-py3-none-any.whl"]),
            Pkg("httpx", "0.28.1", PYPI, ["httpx-0.28.1-py3-none-any.whl"]),
        )
        uv = FakeUv(export=LOCKED, compile=add_ons)

        plan = bundle(project, "all", uv, monkeypatch=monkeypatch)

        assert names(plan) == {"acme-billing", "acme-geo", "httpx", "fastmcp", "fastmcp-extras"}
        assert "httpx==0.28.1" in uv.constraints  # Add-ons resolve against the lock's pins.

    def test_a_git_dependency_is_refused_by_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        locked = pylock(Pkg("other", "1.0", vcs=True))

        with pytest.raises(BundleRefusedError, match="other 1.0"):
            bundle(project, "all", FakeUv(export=locked), monkeypatch=monkeypatch)

    def test_the_build_backend_is_bundled_when_the_runner_builds_the_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(
            tmp_path / "srv",
            {
                "pyproject.toml": (
                    '[project]\nname = "srv"\nversion = "0.1.0"\ndependencies = ["httpx"]\n'
                    '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
                ),
                "server.py": "",
            },
        )
        uv = FakeUv(compile=pylock(Pkg("httpx", "0.28.1", PYPI, ["httpx-0.28.1-py3-none-any.whl"])))

        bundle(project, "all", uv, monkeypatch=monkeypatch)

        assert uv.calls[0][2] == str(project / "pyproject.toml")
        assert uv.inputs == ["hatchling"]

    def test_a_project_naming_no_build_backend_bundles_pips_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(
            tmp_path / "srv",
            {
                "pyproject.toml": (
                    '[project]\nname = "srv"\nversion = "0.1.0"\ndependencies = ["httpx"]\n'
                ),
                "server.py": "",
            },
        )
        uv = FakeUv(compile=pylock(Pkg("httpx", "0.28.1", PYPI, ["httpx-0.28.1-py3-none-any.whl"])))

        bundle(project, "all", uv, monkeypatch=monkeypatch)

        assert uv.inputs == ["setuptools>=40.8.0"]


class TestTarget:
    def test_an_arm64_runner_gets_linux_aarch64_wheels_never_the_laptops(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.platform", "darwin")
        monkeypatch.setattr("platform.machine", lambda: "arm64")
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)

        plan = bundle(
            project,
            "private",
            FakeUv(export=LOCKED),
            target_runner=runner(architecture="arm64"),
            monkeypatch=monkeypatch,
        )

        files = [w.file for w in plan.wheels]
        assert "acme_geo-0.9.0-cp312-cp312-manylinux_2_28_aarch64.whl" in files
        assert not any("macosx" in f or "x86_64" in f for f in files)
        assert plan.target.arch == "aarch64"

    def test_the_uv_target_is_the_runners(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", {"requirements.txt": "httpx\n", "server.py": ""})
        uv = FakeUv(compile=pylock())

        bundle(
            project, "all", uv, target_runner=runner(architecture="arm64"), monkeypatch=monkeypatch
        )

        args = uv.calls[0]
        assert args[args.index("--python-platform") + 1] == "aarch64-manylinux_2_40"
        assert args[args.index("--python-version") + 1] == "3.12"

    def test_discovery_without_an_architecture_refuses_bundling(self) -> None:
        with pytest.raises(BundleRefusedError, match="doesn't report its runner architecture"):
            runner_target([runner(architecture="")], ENGINE)

    def test_an_engine_that_ignores_bundled_wheels_refuses_bundling(self) -> None:
        with pytest.raises(BundleRefusedError, match="doesn't install bundled dependencies"):
            runner_target([runner(bundled_dependencies=0)], ENGINE)

    def test_an_unknown_architecture_is_refused_rather_than_guessed(self) -> None:
        with pytest.raises(BundleRefusedError, match="riscv64"):
            runner_target([runner(architecture="riscv64")], ENGINE)

    def test_discovery_reads_architecture_and_tolerates_junk(self) -> None:
        discovery = DeploymentsDiscovery.model_validate({
            "enabled": True,
            "runners": [
                {"language": "python", "version": "3.12", "platform": "manylinux_2_41",
                 "architecture": "amd64", "bundled_dependencies": 1},
                {"language": "python", "version": "3.13", "architecture": 7,
                 "bundled_dependencies": "yes"},
            ],
        })  # fmt: skip

        assert discovery.runners[0].architecture == "amd64"
        assert discovery.runners[0].bundled_dependencies == 1
        assert discovery.runners[1].architecture == ""
        assert discovery.runners[1].bundled_dependencies == 0

    def test_a_wheel_for_another_platform_is_refused_by_name(self, tmp_path: Path) -> None:
        wheel = BundledWheel(
            "acme-geo", "0.9.0", "acme_geo-0.9.0-cp312-cp312-macosx_11_0_arm64.whl", "x", 1,
            tmp_path / "w", "acme", True,
        )  # fmt: skip

        with pytest.raises(
            BundleRefusedError, match="acme_geo-0.9.0-cp312-cp312-macosx_11_0_arm64.whl"
        ):
            check_wheel_tags([wheel], X86)

    def test_a_newer_glibc_than_the_runners_is_refused(self, tmp_path: Path) -> None:
        wheel = BundledWheel(
            "a", "1", "a-1-cp312-cp312-manylinux_2_42_x86_64.whl", "x", 1,
            tmp_path / "w", "acme", True,
        )  # fmt: skip

        with pytest.raises(BundleRefusedError):
            check_wheel_tags([wheel], X86)


class TestRefusals:
    def test_a_package_with_no_compatible_wheel_is_named_with_a_fix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        locked = pylock(Pkg("psycopg2", "2.9.9", PYPI, []), Pkg("acme-billing", "2.3.1", ACME, []))

        with pytest.raises(BundleRefusedError) as e:
            bundle(project, "all", FakeUv(export=locked), monkeypatch=monkeypatch)

        message = str(e.value)
        assert "psycopg2 2.9.9: use psycopg[binary] instead" in message
        assert "acme-billing 2.3.1: publish a wheel" in message
        assert "cp312 / manylinux_2_41 / x86_64" in message

    def test_a_bundled_version_that_differs_from_the_local_run_is_refused_naming_both(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)

        with pytest.raises(BundleRefusedError) as e:
            bundle(
                project,
                "private",
                FakeUv(export=LOCKED),
                local={"acme-billing": "2.3.0", "acme-geo": "0.9.0"},
                monkeypatch=monkeypatch,
            )

        assert "acme-billing: bundled 2.3.1, local run 2.3.0" in str(e.value)
        assert "acme-geo" not in str(e.value)

    def test_bundling_without_uv_on_path_is_refused_with_a_fix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        monkeypatch.setattr(deploy_bundle, "find_uv", lambda: None)
        bundling = Bundling(mode="private", target=runner_target([runner()], ENGINE))

        with pytest.raises(BundleRefusedError, match=r"uv isn't installed.*`pip install uv`"):
            bundling.build(project, "mcp", python=None, workdir=tmp_path)

    def test_a_download_that_doesnt_match_its_published_hash_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)

        def tampered(url: str, dest: Path, credentials: tuple[str, str] | None) -> None:
            dest.write_bytes(b"something else")

        with pytest.raises(BundleRefusedError, match="doesn't match the sha256"):
            bundle(
                project, "private", FakeUv(export=LOCKED), downloads=tampered,
                monkeypatch=monkeypatch,
            )  # fmt: skip

    def test_private_index_credentials_come_from_the_authors_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("UV_INDEX_ACME_USERNAME", "ci")
        monkeypatch.setenv("UV_INDEX_ACME_PASSWORD", "t0ken")
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        downloads = FakeDownloads()

        bundle(project, "all", FakeUv(export=LOCKED), downloads=downloads, monkeypatch=monkeypatch)

        sent = dict(downloads.calls)
        assert sent[f"{ACME}/acme-billing/acme_billing-2.3.1-py3-none-any.whl"] == ("ci", "t0ken")
        assert (
            sent["https://files.pythonhosted.org/packages/xx/httpx-0.28.1-py3-none-any.whl"] is None
        )


class TestLocalRun:
    def test_the_interpreters_installed_versions_are_read_by_canonical_name(self) -> None:
        versions = local_versions(Path(sys.executable))

        assert versions is not None
        assert versions["pytest"] == pytest.__version__

    def test_no_interpreter_means_no_local_run_to_compare(self) -> None:
        assert local_versions(None) is None

    def test_an_interpreter_that_wont_run_refuses_rather_than_skip_the_comparison(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(BundleRefusedError, match="missing-python"):
            local_versions(tmp_path / "missing-python")


class TestPacking:
    def test_unset_or_off_packs_the_bundle_as_today(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        uv = FakeUv(export=LOCKED)
        today = members(create_mcp_bundle(project))

        for mode in (None, "off"):
            assert deploy(project, mode, uv, monkeypatch=monkeypatch) == today
        assert uv.calls == []

    def test_the_wheels_and_a_manifest_are_packed_and_index_config_is_not(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        downloads = FakeDownloads()

        files = deploy(
            project, "private", FakeUv(export=LOCKED), downloads=downloads, monkeypatch=monkeypatch
        )

        wheels = {n.rsplit("/", 1)[-1] for n in files if n.startswith("srv/vendor/wheels/")}
        assert wheels == {
            "acme_billing-2.3.1-py3-none-any.whl",
            "acme_geo-0.9.0-cp312-cp312-manylinux_2_28_x86_64.whl",
            "manifest.json",
        }
        bundled = manifest(files)
        assert bundled["version"] == 1
        assert bundled["mode"] == "private"
        assert bundled["target"] == {
            "python": "3.12",
            "implementation": "cp",
            "platform": "manylinux_2_41",
            "arch": "x86_64",
        }
        assert {(w["name"], w["version"], w["sha256"]) for w in bundled["wheels"]} == {
            ("acme-billing", "2.3.1", sha("acme_billing-2.3.1-py3-none-any.whl")),
            ("acme-geo", "0.9.0", sha("acme_geo-0.9.0-cp312-cp312-manylinux_2_28_x86_64.whl")),
        }
        packed = files["srv/pyproject.toml"].decode()
        assert "tool.uv.index" not in packed
        assert ACME not in packed
        assert 'other = { git = "https://github.com/acme/other" }' in packed
        assert (project / "pyproject.toml").read_text() == UV_LOCK_PROJECT["pyproject.toml"]
        assert files["srv/uv.lock"] == (project / "uv.lock").read_bytes()

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            ("private", {"acme-billing": True, "acme-geo": True}),
            ("all", {"acme-billing": True, "acme-geo": True, "httpx": False, "fastmcp": False}),
        ],
    )
    def test_the_manifest_says_which_packages_are_private_but_not_their_index(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
        expected: dict[str, bool],
    ) -> None:
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)
        without_windows_only = LOCKED.split('[[packages]]\nname = "pywin32"')[0]

        files = deploy(project, mode, FakeUv(export=without_windows_only), monkeypatch=monkeypatch)

        assert {w["name"]: w["private"] for w in manifest(files)["wheels"]} == expected
        assert ACME not in files["srv/vendor/wheels/manifest.json"].decode()

    def test_requirements_index_options_are_stripped_from_the_packed_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(
            tmp_path / "srv",
            {"requirements.txt": f"--index-url {ACME}\nacme-billing==2.3.1\n", "server.py": ""},
        )
        resolved = pylock(
            Pkg("acme-billing", "2.3.1", None, ["acme_billing-2.3.1-py3-none-any.whl"])
        )
        resolved = resolved.replace(
            "https://files.pythonhosted.org/packages/xx", f"{ACME}/acme-billing"
        )
        uv = FakeUv(compile=resolved)

        files = deploy(project, "private", uv, monkeypatch=monkeypatch)

        assert files["srv/requirements.txt"] == b"\nacme-billing==2.3.1\n"
        assert [w["name"] for w in manifest(files)["wheels"]] == ["acme-billing"]
        compile_args = uv.calls[0]
        assert compile_args[compile_args.index("--index-url") + 1] == ACME

    def test_a_bundle_over_the_cap_is_refused_naming_the_cap_and_largest_wheels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(deploy_bundle, "MAX_BUNDLE_BYTES", 2**20 // 1024)  # 1 KiB
        project = write(tmp_path / "srv", {**UV_LOCK_PROJECT, "big.bin": "x" * 2048})

        with pytest.raises(BundleRefusedError) as e:
            deploy(project, "private", FakeUv(export=LOCKED), monkeypatch=monkeypatch)

        assert "over the 0 MiB cap" in str(e.value)
        assert "acme-geo 0.9.0" in str(e.value)

    def test_a_bundle_over_the_upload_cap_is_refused_before_the_engine_answers_413(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(deploy_bundle, "MAX_UPLOAD_BYTES", 100)
        project = write(tmp_path / "srv", UV_LOCK_PROJECT)

        with pytest.raises(BundleRefusedError) as e:
            deploy(project, "private", FakeUv(export=LOCKED), monkeypatch=monkeypatch)

        assert "upload cap" in str(e.value)
        assert "acme-billing 2.3.1" in str(e.value)


class TestMode:
    @pytest.mark.parametrize(
        ("flag", "configured", "mode"),
        [(None, None, "off"), (None, "private", "private"), ("all", "private", "all"),
         ("off", "all", "off"), ("ALL", None, "all")],
    )  # fmt: skip
    def test_the_flag_overrides_the_file(
        self, flag: str | None, configured: str | None, mode: str
    ) -> None:
        assert bundle_mode(flag, configured) == mode

    def test_the_deploy_config_takes_the_setting(self, tmp_path: Path) -> None:
        write(tmp_path, {"pyproject.toml": '[tool.arcade.deploy]\nbundle_dependencies = "all"\n'})

        assert load_deploy_config(tmp_path).bundle_dependencies == "all"

    def test_the_deploy_config_refuses_another_value(self, tmp_path: Path) -> None:
        write(tmp_path, {"pyproject.toml": '[tool.arcade.deploy]\nbundle_dependencies = "some"\n'})

        with pytest.raises(DeployConfigError, match="bundle_dependencies"):
            load_deploy_config(tmp_path)


class TestStripping:
    def test_uv_index_tables_and_their_sources_go(self) -> None:
        text = (
            '[project]\nname = "srv"\n\n'
            '[[tool.uv.index]]\nname = "acme"\nurl = "https://a.test/simple"\nexplicit = true\n\n'
            '[[tool.uv.index]]\nname = "geo"\nurl = "https://g.test/simple"\n\n'
            "[tool.uv.sources]\n"
            'acme-billing = { index = "acme" }\n'
            'acme-geo = [\n  { index = "geo", marker = "sys_platform == \'linux\'" },\n]\n'
            'other = { git = "https://github.com/acme/other" }\n\n'
            '[tool.uv.sources."acme-maps"]\nindex = "acme"\n\n'
            "[tool.ruff]\nline-length = 100\n"
        )

        stripped = strip_uv_indexes(text)

        assert "a.test" not in stripped and "g.test" not in stripped
        assert "acme-billing" not in stripped and "acme-geo" not in stripped
        assert "acme-maps" not in stripped
        assert 'other = { git = "https://github.com/acme/other" }' in stripped
        assert "[tool.ruff]\nline-length = 100\n" in stripped

    def test_an_index_key_under_tool_uv_goes(self) -> None:
        text = '[tool.uv]\nindex = [\n  { name = "acme", url = "https://a.test/simple" },\n]\npackage = false\n'

        stripped = strip_uv_indexes(text)

        assert "a.test" not in stripped
        assert "package = false" in stripped

    def test_index_url_settings_go_too(self) -> None:
        text = (
            '[tool.uv]\nindex-url = "https://a.test/simple"\n'
            'extra-index-url = ["https://b.test/simple"]\npackage = false\n\n'
            '[tool.uv.pip]\nfind-links = ["https://c.test/wheels"]\ngenerate-hashes = true\n'
        )

        stripped = strip_uv_indexes(text)

        assert "a.test" not in stripped and "b.test" not in stripped and "c.test" not in stripped
        assert "package = false" in stripped and "generate-hashes = true" in stripped

    def test_the_projects_uv_toml_loses_its_indexes_in_the_packed_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uv_toml = (
            'index-url = "https://mirror.test/simple"\n\n'
            '[[index]]\nname = "acme"\nurl = "https://pypi.acme.test/simple"\n\n'
            '[sources]\nacme-billing = { index = "acme" }\n\n'
            '[pip]\nextra-index-url = ["https://b.test/simple"]\n'
        )
        project = write(tmp_path / "srv", {**UV_LOCK_PROJECT, "uv.toml": uv_toml})

        files = deploy(project, "private", FakeUv(export=LOCKED), monkeypatch=monkeypatch)

        packed = files["srv/uv.toml"].decode()
        for host in ("mirror.test", "pypi.acme.test", "b.test", "acme-billing"):
            assert host not in packed
        assert (project / "uv.toml").read_text() == uv_toml

    def test_a_form_it_cant_strip_is_refused_rather_than_packed(self) -> None:
        text = '[tool]\nuv = { index = [{ name = "acme", url = "https://a.test/simple" }] }\n'

        with pytest.raises(ProjectCheckError, match="couldn't remove"):
            strip_uv_indexes(text)

    def test_keep_index_config_packs_the_index_settings_as_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write(
            tmp_path / "srv",
            {**UV_LOCK_PROJECT, "requirements.txt": f"--index-url {ACME}\nhttpx\n"},
        )

        files = deploy(
            project, "private", FakeUv(export=LOCKED), keep_index_config=True,
            monkeypatch=monkeypatch,
        )  # fmt: skip

        assert files["srv/pyproject.toml"] == (project / "pyproject.toml").read_bytes()
        assert files["srv/requirements.txt"] == (project / "requirements.txt").read_bytes()
        assert [w["name"] for w in manifest(files)["wheels"]] == ["acme-billing", "acme-geo"]

    def test_the_deploy_config_takes_keep_index_config(self, tmp_path: Path) -> None:
        write(tmp_path, {"pyproject.toml": "[tool.arcade.deploy]\nkeep_index_config = true\n"})

        assert load_deploy_config(tmp_path).keep_index_config is True

    def test_requirements_index_options_go(self) -> None:
        text = "-i https://a.test/simple\n--extra-index-url=https://b.test\n-f ./wheels\nhttpx\n"

        assert strip_index_options(text) == "\n\n\nhttpx\n"

    def test_a_continued_index_option_goes_with_its_url(self) -> None:
        text = "--extra-index-url \\\n  https://u:p@private.example/simple\nhttpx\n"

        assert strip_index_options(text) == "\n\nhttpx\n"
