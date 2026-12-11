"""Index credentials stay out of bundles; the author's own index config is used."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from arcade_cli.context import DeploymentsRunner
from arcade_cli.deploy_bundle import credentials_for
from arcade_cli.deploy_checks import ProjectCheckError
from arcade_cli.deploy_indexes import (
    AuthorIndexes,
    Index,
    bundle_extra_index_warning,
    find_credentials,
    load_author_indexes,
    pip_extra_index_warning,
    refuse_index_credentials,
)
from arcade_cli.deploy_wheels import check_wheels

# Where pip reads the user's config file on this platform, with no APPDATA set.
PIP_USER_FILE = "pip/pip.ini" if sys.platform == "win32" else ".config/pip/pip.conf"
RUNNERS = [DeploymentsRunner(language="python", version="3.12", platform="manylinux_2_41")]
SECRET = "s3cr3t-t0ken"


def write(project: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return project


def refusal(project: Path, protocol: str = "mcp") -> str:
    with pytest.raises(ProjectCheckError) as e:
        refuse_index_credentials(project, protocol)  # type: ignore[arg-type]
    return str(e.value)


class TestCredentialsAreRefused:
    def test_requirements_txt_names_file_and_line_and_redacts_the_password(
        self, tmp_path: Path
    ) -> None:
        write(
            tmp_path,
            {
                "requirements.txt": (
                    f"httpx==0.28.1\n--extra-index-url https://ci:{SECRET}@pypi.acme.test/simple\n"
                )
            },
        )

        message = refusal(tmp_path)

        assert "requirements.txt line 2" in message
        assert "https://ci:***@pypi.acme.test/simple" in message
        assert SECRET not in message
        assert 'bundle_dependencies = "private"' in message

    @pytest.mark.parametrize(
        ("files", "where"),
        [
            pytest.param(
                {
                    "requirements.txt": "-r requirements/base.txt\n",
                    "requirements/base.txt": f"-i https://{SECRET}@pypi.acme.test/simple\nhttpx\n",
                },
                "requirements/base.txt line 1",
                id="r-include",
            ),
            pytest.param(
                {
                    "fastmcp.json": '{"environment": {"requirements": "deps.txt"}}',
                    "deps.txt": f"--index-url https://u:{SECRET}@pypi.acme.test/simple\n",
                },
                "deps.txt line 1",
                id="fastmcp-json-requirements",
            ),
            pytest.param(
                {
                    "pyproject.toml": (
                        '[project]\nname = "srv"\nversion = "0.1.0"\n\n'
                        '[[tool.uv.index]]\nname = "acme"\n'
                        f'url = "https://ci:{SECRET}@pypi.acme.test/simple"\n'
                    )
                },
                "pyproject.toml line 7",
                id="pyproject-uv-index",
            ),
            pytest.param(
                {
                    "uv.lock": (
                        'version = 1\n\n[[package]]\nname = "acme-billing"\nversion = "2.3.1"\n'
                        f'source = {{ registry = "https://ci:{SECRET}@pypi.acme.test/simple" }}\n'
                    )
                },
                "uv.lock line 6",
                id="uv-lock-source",
            ),
            pytest.param(
                {"requirements.txt": f"acme @ git+https://{SECRET}@github.com/acme/acme.git\n"},
                "requirements.txt line 1",
                id="git-https-token",
            ),
            pytest.param(
                {"uv.toml": f'[[index]]\nurl = "https://u:{SECRET}@pypi.acme.test/simple"\n'},
                "uv.toml line 2",
                id="uv-toml",
            ),
        ],
    )
    def test_every_install_source_is_scanned(
        self, tmp_path: Path, files: dict[str, str], where: str
    ) -> None:
        write(tmp_path, files)

        message = refusal(tmp_path)

        assert where in message
        assert SECRET not in message

    def test_a_password_holding_an_at_sign_is_redacted_whole(self, tmp_path: Path) -> None:
        write(tmp_path, {"requirements.txt": "-i https://ci:p@ss@pypi.acme.test/simple\n"})

        message = refusal(tmp_path)

        assert "https://ci:***@pypi.acme.test/simple" in message
        assert "ss@" not in message

    def test_a_url_split_by_a_backslash_continuation_is_found(self, tmp_path: Path) -> None:
        write(
            tmp_path,
            {"requirements.txt": f"httpx\n--extra-index-url https://ci:{SECRET[:4]}\\\n"
             f"{SECRET[4:]}@pypi.acme.test/simple\n"},
        )  # fmt: skip

        message = refusal(tmp_path)

        assert "requirements.txt line 2: https://ci:***@pypi.acme.test/simple" in message
        assert SECRET[4:] not in message

    def test_an_arcade_bundle_leaves_uv_lock_behind_so_it_isnt_scanned(
        self, tmp_path: Path
    ) -> None:
        write(
            tmp_path,
            {"uv.lock": f'source = {{ registry = "https://u:{SECRET}@pypi.acme.test/simple" }}\n'},
        )

        refuse_index_credentials(tmp_path, "arcade")

    def test_index_lines_without_credentials_are_allowed(self, tmp_path: Path) -> None:
        write(
            tmp_path,
            {"requirements.txt": "--index-url https://pypi.acme.test/simple\nhttpx\n"},
        )

        refuse_index_credentials(tmp_path, "mcp")

    def test_an_ssh_user_name_is_not_a_credential(self, tmp_path: Path) -> None:
        write(tmp_path, {"requirements.txt": "acme @ git+ssh://git@github.com/acme/acme.git\n"})

        refuse_index_credentials(tmp_path, "mcp")

    def test_the_packed_copy_is_what_counts(self, tmp_path: Path) -> None:
        write(tmp_path, {"requirements.txt": f"-i https://u:{SECRET}@pypi.acme.test/simple\n"})
        packed = {(tmp_path / "requirements.txt").resolve(): "\n"}

        refuse_index_credentials(tmp_path, "mcp", packed)

    def test_includes_outside_the_project_arent_in_the_bundle(self, tmp_path: Path) -> None:
        project = tmp_path / "srv"
        write(tmp_path, {"shared.txt": f"-i https://u:{SECRET}@pypi.acme.test/simple\n"})
        write(project, {"requirements.txt": "-r ../shared.txt\n"})

        refuse_index_credentials(project, "mcp")

    def test_email_addresses_and_versions_are_not_urls(self) -> None:
        files = [
            ("pyproject.toml", 'authors = [{ email = "dev@example.com" }]\n'),
            ("requirements.txt", "acme @ https://github.com/acme/acme/archive/v1@main.zip\n"),
        ]

        assert find_credentials(files) == []


class TestAuthorIndexConfig:
    def test_uv_environment_and_config_files_are_read(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        project = write(
            tmp_path / "srv",
            {
                "pyproject.toml": (
                    '[project]\nname = "srv"\n\n[[tool.uv.index]]\nname = "acme"\n'
                    'url = "https://pypi.acme.test/simple"\nexplicit = true\n'
                ),
            },
        )
        write(
            home,
            {".config/uv/uv.toml": '[[index]]\nname = "geo"\nurl = "https://geo.test/simple"\n'},
        )
        env = {
            "UV_INDEX": "corp=https://corp.test/simple",
            "UV_DEFAULT_INDEX": "https://mirror.test/simple",
        }

        indexes = load_author_indexes(project, env=env, home=home)

        urls = {(i.name, i.url) for i in indexes.uv}
        assert ("corp", "https://corp.test/simple") in urls
        assert (None, "https://mirror.test/simple") in urls
        assert ("acme", "https://pypi.acme.test/simple") in urls
        assert ("geo", "https://geo.test/simple") in urls
        assert indexes.pip == []

    def test_a_projects_uv_toml_replaces_its_tool_uv_settings(self, tmp_path: Path) -> None:
        project = write(
            tmp_path / "srv",
            {
                "pyproject.toml": (
                    '[[tool.uv.index]]\nname = "acme"\nurl = "https://pypi.acme.test/simple"\n'
                ),
                "uv.toml": '[[index]]\nname = "geo"\nurl = "https://geo.test/simple"\n',
            },
        )

        indexes = load_author_indexes(project, env={}, home=tmp_path / "home")

        assert [i.name for i in indexes.uv] == ["geo"]

    @pytest.mark.parametrize("variable", ["UV_NO_CONFIG", "UV_CONFIG_FILE"])
    def test_uv_no_config_or_config_file_drops_the_projects_settings(
        self, tmp_path: Path, variable: str
    ) -> None:
        project = write(
            tmp_path / "srv",
            {"pyproject.toml": '[[tool.uv.index]]\nname = "acme"\nurl = "https://a.test/simple"\n'},
        )
        other = write(
            tmp_path / "cfg", {"uv.toml": '[[index]]\nname = "ci"\nurl = "https://ci.test"\n'}
        )
        value = "1" if variable == "UV_NO_CONFIG" else str(other / "uv.toml")

        indexes = load_author_indexes(project, env={variable: value}, home=tmp_path / "home")

        assert [i.name for i in indexes.uv] == ([] if variable == "UV_NO_CONFIG" else ["ci"])

    def test_pip_config_file_replaces_the_users_pip_config(self, tmp_path: Path) -> None:
        home = write(
            tmp_path / "home", {PIP_USER_FILE: "[global]\nindex-url = https://user.test\n"}
        )
        ci = write(tmp_path / "ci", {"pip.conf": "[global]\nextra-index-url = https://ci.test\n"})

        indexes = load_author_indexes(
            tmp_path, env={"PIP_CONFIG_FILE": str(ci / "pip.conf")}, home=home
        )

        assert [i.url for i in indexes.pip if "test" in i.url] == ["https://ci.test"]

    def test_the_virtualenvs_pip_file_is_read_by_its_platform_name(self, tmp_path: Path) -> None:
        name = "pip.ini" if sys.platform == "win32" else "pip.conf"
        venv = write(tmp_path / "venv", {name: "[global]\nindex-url = https://venv.test\n"})

        indexes = load_author_indexes(
            tmp_path, env={"VIRTUAL_ENV": str(venv)}, home=tmp_path / "home"
        )

        assert "https://venv.test" in [i.url for i in indexes.pip]

    def test_macos_reads_pips_application_support_directory_when_it_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        home = write(
            tmp_path / "home",
            {
                "Library/Application Support/pip/pip.conf": "[global]\nindex-url = https://lib.test\n",
                ".config/pip/pip.conf": "[global]\nindex-url = https://xdg.test\n",
            },
        )

        indexes = load_author_indexes(tmp_path, env={}, home=home)

        assert [i.url for i in indexes.pip if i.url.endswith(".test")] == ["https://lib.test"]

    def test_macos_falls_back_to_dot_config_and_skips_etc(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        home = write(
            tmp_path / "home", {".config/pip/pip.conf": "[global]\nindex-url = https://xdg.test\n"}
        )
        site = write(
            tmp_path / "site", {"pip/pip.conf": "[global]\nextra-index-url = https://s.test\n"}
        )

        indexes = load_author_indexes(tmp_path, env={"XDG_DATA_DIRS": str(site)}, home=home)

        assert [i.url for i in indexes.pip if i.url.endswith(".test")] == [
            "https://xdg.test",
            "https://s.test",
        ]

    def test_macos_reads_a_homebrew_pythons_pip_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        brew = write(
            tmp_path / "brew", {"share/pip/pip.conf": "[global]\nindex-url = https://brew.test\n"}
        )
        framework = f"{brew.as_posix()}/opt/python@3.13/Frameworks/Python.framework/Versions/3.13"
        monkeypatch.setattr(sys, "base_prefix", framework)

        indexes = load_author_indexes(tmp_path, env={}, home=tmp_path / "home")

        assert [i.url for i in indexes.pip if i.url.endswith(".test")] == ["https://brew.test"]

    def test_macos_reads_homebrew_prefix_and_xdg_data_dirs_replaces_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        brew = write(
            tmp_path / "brew", {"share/pip/pip.conf": "[global]\nindex-url = https://brew.test\n"}
        )
        site = write(tmp_path / "site", {"pip/pip.conf": "[global]\nindex-url = https://s.test\n"})
        home = tmp_path / "home"

        brewed = load_author_indexes(tmp_path, env={"HOMEBREW_PREFIX": str(brew)}, home=home)
        xdg = load_author_indexes(
            tmp_path, env={"HOMEBREW_PREFIX": str(brew), "XDG_DATA_DIRS": str(site)}, home=home
        )

        assert [i.url for i in brewed.pip if i.url.endswith(".test")] == ["https://brew.test"]
        assert [i.url for i in xdg.pip if i.url.endswith(".test")] == ["https://s.test"]

    def test_homebrew_prefix_wins_over_the_interpreters_and_skips_the_standard_ones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        cli = write(
            tmp_path / "cli", {"share/pip/pip.conf": "[global]\nindex-url = https://cli.test\n"}
        )
        shell = write(
            tmp_path / "sh", {"share/pip/pip.conf": "[global]\nindex-url = https://sh.test\n"}
        )
        framework = f"{cli.as_posix()}/opt/python@3.12/Frameworks/Python.framework/Versions/3.12"
        monkeypatch.setattr(sys, "base_prefix", framework)
        monkeypatch.setattr("arcade_cli.deploy_indexes._HOMEBREW_PREFIXES", (str(tmp_path / "x"),))

        indexes = load_author_indexes(
            tmp_path, env={"HOMEBREW_PREFIX": str(shell)}, home=tmp_path / "home"
        )

        assert [i.url for i in indexes.pip if i.url.endswith(".test")] == ["https://sh.test"]

    def test_standard_homebrew_prefixes_are_read_when_none_is_known(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(sys, "base_prefix", "/usr")
        brew = write(
            tmp_path / "brew", {"share/pip/pip.conf": "[global]\nindex-url = https://brew.test\n"}
        )
        monkeypatch.setattr("arcade_cli.deploy_indexes._HOMEBREW_PREFIXES", (str(brew),))

        indexes = load_author_indexes(tmp_path, env={}, home=tmp_path / "home")

        assert [i.url for i in indexes.pip if i.url.endswith(".test")] == ["https://brew.test"]

    def test_pip_config_files_are_read(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        write(
            home,
            {
                PIP_USER_FILE: (
                    "[global]\nindex-url = https://pypi.acme.test/simple\n"
                    "extra-index-url = https://more.acme.test/simple\n"
                )
            },
        )

        indexes = load_author_indexes(tmp_path, env={}, home=home)

        assert [(i.url, i.default) for i in indexes.pip] == [
            ("https://pypi.acme.test/simple", True),
            ("https://more.acme.test/simple", False),
        ]

    def test_pip_index_url_in_the_environment_keeps_the_config_files_extra_indexes(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        write(
            home,
            {
                PIP_USER_FILE: (
                    "[global]\nindex-url = https://file.test/simple\n"
                    "extra-index-url = https://more.acme.test/simple\n"
                )
            },
        )

        indexes = load_author_indexes(
            tmp_path, env={"PIP_INDEX_URL": "https://env.test/simple"}, home=home
        )

        assert [i.url for i in indexes.pip] == [
            "https://env.test/simple",
            "https://more.acme.test/simple",
        ]

    def test_pip_extra_index_url_warns_about_dependency_confusion(self, tmp_path: Path) -> None:
        indexes = load_author_indexes(
            tmp_path, env={"PIP_EXTRA_INDEX_URL": "https://more.acme.test/simple"}, home=tmp_path
        )

        warning = pip_extra_index_warning(indexes)

        assert warning is not None
        assert "PIP_EXTRA_INDEX_URL" in warning
        assert "dependency confusion" in warning
        assert "[tool.uv.sources]" in warning

    def test_no_pip_config_means_no_warning(self, tmp_path: Path) -> None:
        assert pip_extra_index_warning(load_author_indexes(tmp_path, env={}, home=tmp_path)) is None

    def test_extra_index_url_in_the_bundle_warns_too(self, tmp_path: Path) -> None:
        write(tmp_path, {"requirements.txt": "--extra-index-url https://more.test/simple\nhttpx\n"})

        warning = bundle_extra_index_warning(tmp_path)

        assert warning is not None and "requirements.txt" in warning


class FakeUv:
    """Resolves everything and records the arguments uv was called with."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(
        self, args: list[str], stdin: str, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[0] == "export":
            return subprocess.CompletedProcess(args, 0, "acme-billing==2.3.1\n", "")
        return subprocess.CompletedProcess(args, 0, "acme-billing==2.3.1\n", "")

    def resolve_args(self) -> list[str]:
        return next(
            c for c in self.calls if c[:2] == ["pip", "compile"] and "--only-binary" not in c
        )


class TestTheWheelCheckUsesTheAuthorsIndexes:
    def test_pip_config_is_passed_to_uv(self, tmp_path: Path) -> None:
        write(tmp_path, {"requirements.txt": "acme-billing==2.3.1\n"})
        indexes = AuthorIndexes(
            pip=[Index("https://pypi.acme.test/simple", default=True, source="pip.conf")]
        )
        uv = FakeUv()

        check_wheels(tmp_path, protocol="mcp", runners=RUNNERS, run_uv=uv, indexes=indexes)

        args = uv.resolve_args()
        assert args[args.index("--default-index") + 1] == "https://pypi.acme.test/simple"

    def test_pip_config_gives_way_to_the_bundles_own_index_lines(self, tmp_path: Path) -> None:
        write(tmp_path, {"requirements.txt": "-i https://bundle.test/simple\nacme-billing\n"})
        indexes = AuthorIndexes(pip=[Index("https://pypi.acme.test/simple", default=True)])
        uv = FakeUv()

        check_wheels(tmp_path, protocol="mcp", runners=RUNNERS, run_uv=uv, indexes=indexes)

        args = uv.resolve_args()
        assert "https://pypi.acme.test/simple" not in args
        assert args[args.index("--index-url") + 1] == "https://bundle.test/simple"

    def test_a_locked_private_registry_is_passed_by_its_configured_name(
        self, tmp_path: Path
    ) -> None:
        write(
            tmp_path,
            {
                "pyproject.toml": '[project]\nname = "srv"\nversion = "0.1.0"\n',
                "uv.lock": (
                    'version = 1\n\n[[package]]\nname = "acme-billing"\nversion = "2.3.1"\n'
                    'source = { registry = "https://pypi.acme.test/simple" }\n\n'
                    '[[package]]\nname = "httpx"\nversion = "0.28.1"\n'
                    'source = { registry = "https://pypi.org/simple" }\n'
                ),
            },
        )
        indexes = AuthorIndexes(
            uv=[Index("https://pypi.acme.test/simple/", name="acme", explicit=True)]
        )
        uv = FakeUv()

        check_wheels(tmp_path, protocol="mcp", runners=RUNNERS, run_uv=uv, indexes=indexes)

        args = uv.resolve_args()
        assert args[args.index("--index") + 1] == "acme=https://pypi.acme.test/simple"
        assert "https://pypi.org/simple" not in args

    def test_pyproject_with_uv_sources_is_resolved_as_a_file(self, tmp_path: Path) -> None:
        write(
            tmp_path,
            {
                "pyproject.toml": (
                    '[project]\nname = "srv"\nversion = "0.1.0"\ndependencies = ["acme-billing"]\n\n'
                    '[[tool.uv.index]]\nname = "acme"\nurl = "https://pypi.acme.test/simple"\n'
                    'explicit = true\n\n[tool.uv.sources]\nacme-billing = { index = "acme" }\n'
                )
            },
        )
        uv = FakeUv()

        check_wheels(tmp_path, protocol="mcp", runners=RUNNERS, run_uv=uv, indexes=AuthorIndexes())

        assert uv.resolve_args()[2] == str(tmp_path / "pyproject.toml")

    def test_no_index_config_anywhere_resolves_as_today(self, tmp_path: Path) -> None:
        write(tmp_path, {"requirements.txt": "acme-billing==2.3.1\n"})
        uv = FakeUv()

        check_wheels(tmp_path, protocol="mcp", runners=RUNNERS, run_uv=uv, indexes=AuthorIndexes())

        args = uv.resolve_args()
        assert not {"--index", "--default-index", "--index-url", "--extra-index-url"} & set(args)


class TestDownloadCredentials:
    URL = "https://pypi.acme.test/simple/acme-billing/acme_billing-2.3.1-py3-none-any.whl"

    def test_named_index_credentials_come_from_uv_index_env(self, tmp_path: Path) -> None:
        indexes = AuthorIndexes(uv=[Index("https://pypi.acme.test/simple", name="acme-corp")])
        env = {"UV_INDEX_ACME_CORP_USERNAME": "ci", "UV_INDEX_ACME_CORP_PASSWORD": SECRET}

        assert credentials_for(self.URL, None, indexes, env, tmp_path, None) == ("ci", SECRET)

    def test_userinfo_in_the_authors_own_config_is_used(self, tmp_path: Path) -> None:
        indexes = AuthorIndexes(uv=[Index(f"https://ci:{SECRET}@pypi.acme.test/simple")])

        assert credentials_for(self.URL, None, indexes, {}, tmp_path, None) == ("ci", SECRET)

    def test_a_token_in_the_url_user_name_is_sent(self, tmp_path: Path) -> None:
        indexes = AuthorIndexes(uv=[Index(f"https://{SECRET}@pypi.acme.test/simple")])

        assert credentials_for(self.URL, None, indexes, {}, tmp_path, None) == (SECRET, "")

    def test_a_url_user_name_takes_its_password_from_uv_index_env(self, tmp_path: Path) -> None:
        indexes = AuthorIndexes(uv=[Index("https://ci@pypi.acme.test/simple", name="acme")])
        env = {"UV_INDEX_ACME_PASSWORD": SECRET}

        assert credentials_for(self.URL, None, indexes, env, tmp_path, None) == ("ci", SECRET)

    def test_netrc_is_used(self, tmp_path: Path) -> None:
        write(tmp_path, {"netrc": f"machine pypi.acme.test login ci password {SECRET}\n"})
        (tmp_path / "netrc").chmod(0o600)

        found = credentials_for(
            self.URL, None, AuthorIndexes(), {"NETRC": str(tmp_path / "netrc")}, tmp_path, None
        )

        assert found == ("ci", SECRET)

    def test_uv_auth_is_asked_for_the_configured_user_name(self, tmp_path: Path) -> None:
        indexes = AuthorIndexes(uv=[Index("https://pypi.acme.test/simple", name="acme")])
        calls: list[list[str]] = []

        def uv(args: list[str], stdin: str, timeout: int) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, f"{SECRET}\n", "")

        found = credentials_for(
            self.URL, None, indexes, {"UV_INDEX_ACME_USERNAME": "ci"}, tmp_path, uv
        )

        assert found == ("ci", SECRET)
        assert calls == [["auth", "token", "https://pypi.acme.test/simple", "--username", "ci"]]

    def test_uv_auth_without_a_user_name_uses_its_token_user(self, tmp_path: Path) -> None:
        indexes = AuthorIndexes(uv=[Index("https://pypi.acme.test/simple", name="acme")])

        def uv(args: list[str], stdin: str, timeout: int) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, SECRET, "")

        assert credentials_for(self.URL, None, indexes, {}, tmp_path, uv) == ("__token__", SECRET)

    def test_credentials_never_go_to_another_host(self, tmp_path: Path) -> None:
        indexes = AuthorIndexes(uv=[Index(f"https://ci:{SECRET}@pypi.acme.test/simple")])
        url = "https://files.cdn.test/acme_billing-2.3.1-py3-none-any.whl"

        found = credentials_for(url, "https://pypi.acme.test/simple", indexes, {}, tmp_path, None)

        assert found is None
