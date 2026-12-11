"""Bundling a server's dependencies as wheels for the runner: resolve and download."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from arcade_cli import deploy_bundle
from arcade_cli.context import DeploymentsDiscovery, DeploymentsRunner
from arcade_cli.deploy_bundle import (
    BundledWheel,
    BundlePlan,
    BundleRefusedError,
    Bundling,
    RunnerTarget,
    check_wheel_tags,
    runner_target,
)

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
            tmp_path / "w", "acme",
        )  # fmt: skip

        with pytest.raises(
            BundleRefusedError, match="acme_geo-0.9.0-cp312-cp312-macosx_11_0_arm64.whl"
        ):
            check_wheel_tags([wheel], X86)

    def test_a_newer_glibc_than_the_runners_is_refused(self, tmp_path: Path) -> None:
        wheel = BundledWheel(
            "a", "1", "a-1-cp312-cp312-manylinux_2_42_x86_64.whl", "x", 1, tmp_path / "w", "acme"
        )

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
