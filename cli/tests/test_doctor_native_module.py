# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the doctor check that loads the MCP server's native module."""

import json
import os
import shlex
import shutil
from pathlib import Path

import pytest

from schist.doctor import _compiler_library_dir


_SHELL_LIBRARY_PATH = os.environ.get("LD_LIBRARY_PATH")


def _server_dist(root: Path) -> Path:
    dist = root / "server" / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.js").write_text("")
    (dist / "markdown-parser.js").write_text("")
    # Names the server, so that an entry which runs it through a wrapper counts.
    (root / "server" / "package.json").write_text('{"name": "@schist/mcp-server"}')
    return dist


def _stub_node(root: Path, *, stderr: str = "", status: int = 0,
               passes_if: str = "false", name: str = "bin") -> Path:
    """A `node` that answers the load probe as told, or succeeds when the
    shell test `passes_if` holds."""
    node = root / name / "node"
    node.parent.mkdir(parents=True, exist_ok=True)
    node.write_text(
        f"#!/bin/sh\necho banner\n{passes_if} && exit 0\n"
        f"printf '%s\\n' {shlex.quote(stderr)} >&2\nexit {status}\n")
    node.chmod(0o755)
    return node


@pytest.fixture
def native_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR", "LD_LIBRARY_PATH", "CXX"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("schist.doctor._compiler_library_dir", lambda: None)
    return home


def _entry(node, dist: Path, **fields) -> dict:
    return {"command": str(node), "args": [str(dist / "index.js")], **fields}


def _register(path: Path, **servers) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}))


def _check(vault=None):
    from schist.doctor import check_mcp_native_module

    return check_mcp_native_module(vault)


_LOAD_ERROR = (
    "node:internal/modules/cjs/loader:1921\n"
    "  return process.dlopen(module, path.toNamespacedPath(filename));\n"
    "                 ^\n"
    "\n"
    "Error: /lib64/libstdc++.so.6: version `GLIBCXX_3.4.29' not found "
    "(required by /srv/better_sqlite3.node)\n    at Module.load (loader:1)")


class TestMcpNativeModule:
    def _one(self, home, tmp_path, env=None, **stub):
        _register(home / ".claude.json", schist=_entry(
            _stub_node(tmp_path, **stub), _server_dist(tmp_path), env=env or {}))
        return _check()

    def test_pass_when_it_loads(self, native_home, tmp_path):
        assert self._one(native_home, tmp_path).status == "PASS"

    def test_load_error_is_quoted_and_points_to_the_rebuild_steps(
            self, native_home, tmp_path):
        result = self._one(native_home, tmp_path, stderr=_LOAD_ERROR, status=1)

        assert result.status == "WARN"
        assert "`GLIBCXX_3.4.29' not found" in result.message
        assert "Module.load" not in result.message
        assert "section 7" in result.fix
        assert "LD_LIBRARY_PATH" not in result.fix

    @pytest.mark.parametrize("passes_if, offered", [
        ('[ "$LD_LIBRARY_PATH" = /opt/gcc/lib64 ]', True), ("false", False)])
    def test_library_dir_is_offered_only_when_it_loads_with_it(
            self, native_home, tmp_path, monkeypatch, passes_if, offered):
        monkeypatch.setattr("schist.doctor._compiler_library_dir", lambda: "/opt/gcc/lib64")
        result = self._one(native_home, tmp_path, stderr=_LOAD_ERROR, status=1,
                           passes_if=passes_if)

        assert ('"LD_LIBRARY_PATH": "/opt/gcc/lib64"' in result.fix) is offered

    def test_the_entry_env_is_expanded_and_used(
            self, native_home, tmp_path, monkeypatch):
        monkeypatch.setenv("MY_LIBS", "/x/lib")
        result = self._one(native_home, tmp_path, env={"LD_LIBRARY_PATH": "${MY_LIBS}"},
                           status=1, passes_if='[ "$LD_LIBRARY_PATH" = /x/lib ]')

        assert result.status == "PASS"

    def test_the_probe_gets_home_and_the_launcher_path(
            self, native_home, tmp_path, monkeypatch):
        monkeypatch.setattr("schist.doctor._gui_launch_path", lambda: "/launcher")
        result = self._one(
            native_home, tmp_path, status=1,
            passes_if=f'[ "$PATH:$HOME" = /launcher:{shlex.quote(str(native_home))} ]')

        assert result.status == "PASS"

    def test_the_probe_runs_from_the_root_directory(self, native_home, tmp_path):
        result = self._one(native_home, tmp_path, status=1, passes_if='[ "$PWD" = / ]')

        assert result.status == "PASS"

    def test_a_node_on_the_shell_path_only_is_found(
            self, native_home, tmp_path, monkeypatch):
        node = _stub_node(tmp_path)
        monkeypatch.setenv("PATH", str(node.parent))
        monkeypatch.setattr("schist.doctor._gui_launch_path", lambda: str(tmp_path))
        _register(native_home / ".claude.json",
                  schist=_entry("node", _server_dist(tmp_path)))

        assert _check().status == "PASS"

    def test_another_load_error_has_its_own_message(self, native_home, tmp_path):
        result = self._one(native_home, tmp_path, status=1, stderr=(
            "Error: The module '/srv/better_sqlite3.node'\n"
            "was compiled against a different Node.js version using\n"
            "NODE_MODULE_VERSION 115."))

        assert "NODE_MODULE_VERSION 115" in result.message
        assert "GLIBC" not in result.message

    def test_env_values_are_not_printed(self, native_home, tmp_path):
        result = self._one(native_home, tmp_path, env={"TOKEN": "s3cret-value"},
                           stderr="Error: boom s3cret-value", status=1)

        assert "Error: boom ***" in result.message
        assert "s3cret-value" not in result.message + result.fix

    def test_package_not_installed(self, native_home, tmp_path):
        result = self._one(native_home, tmp_path, status=1,
                           stderr="Error: Cannot find module 'better-sqlite3'")

        assert "not installed" in result.message
        assert "npm install" in result.fix

    @pytest.mark.parametrize("stderr", [
        "node: error while loading shared libraries: libnode.so.127: "
        "cannot open shared object file",
        "node: --no-such-flag is not allowed in NODE_OPTIONS",
    ])
    def test_a_node_that_does_not_run_is_not_a_missing_package(
            self, native_home, tmp_path, stderr):
        result = self._one(native_home, tmp_path, status=9, stderr=stderr)

        assert f"node failed before loading better-sqlite3: {stderr}" in result.message
        assert "install" not in result.fix

    def test_timeout_warns(self, native_home, tmp_path, monkeypatch):
        monkeypatch.setattr("schist.doctor._NATIVE_PROBE_TIMEOUT", 0.2)
        result = self._one(native_home, tmp_path, passes_if="exec sleep 30")

        assert result.status == "WARN"
        assert "did not finish" in result.message

    @pytest.mark.parametrize("fields", [
        {"env": {"A=B": "x"}},
        {"env": {"A": "nul\0byte"}},
        {"command": "no\0de"},
        {"command": "bin/node", "cwd": "~no-such-user"},
        {"args": ["index.js"], "cwd": "~no-such-user"},
    ])
    def test_a_bad_entry_neither_stops_doctor_nor_hides_the_others(
            self, native_home, tmp_path, fields):
        dist = _server_dist(tmp_path)
        node = _stub_node(tmp_path, stderr=_LOAD_ERROR, status=1)
        _register(native_home / ".claude.json",
                  schist={**_entry(node, dist), **fields},
                  **{"schist-2": _entry(node, dist)})

        result = _check()

        assert result.status == "WARN"
        assert "schist-2" in result.message

    def test_a_shared_fix_is_printed_once_and_paths_are_escaped(
            self, native_home, tmp_path):
        dist = _server_dist(tmp_path / "odd\x1bname")
        node = _stub_node(tmp_path, status=1,
                          stderr="Error: Cannot find module 'better-sqlite3'")
        _register(native_home / ".claude.json", schist=_entry(node, dist),
                  **{"schist-2": _entry(node, dist)})

        result = _check()

        assert result.fix.count("npm install") == 1
        assert "\x1b" not in result.fix

    @pytest.mark.parametrize("printed, expected", [
        ("/opt/gcc/lib/../lib64/libstdc++.so.6", "/opt/gcc/lib64"),
        ("libstdc++.so.6", None),
    ])
    def test_the_compiler_names_its_library_directory(
            self, tmp_path, monkeypatch, printed, expected):
        compiler = tmp_path / "g++"
        compiler.write_text(f"#!/bin/sh\necho {shlex.quote(printed)}\n")
        compiler.chmod(0o755)
        monkeypatch.setenv("CXX", str(compiler))

        assert _compiler_library_dir() == expected

    @pytest.mark.parametrize("command", ["/nowhere/node", "npx", "bin/node", "env"])
    def test_skip_without_a_node_to_run(
            self, native_home, tmp_path, monkeypatch, command):
        _stub_node(tmp_path)  # a relative command is not looked up from here
        monkeypatch.chdir(tmp_path)
        _register(native_home / ".claude.json",
                  schist=_entry(command, _server_dist(tmp_path)))

        assert _check().status == "SKIP"

    @pytest.mark.parametrize("args, fields", [
        (["server/dist/index.js"], {"cwd": "."}),
        (["dist/index.js"], {"cwd": "server"}),
        (["server/dist/index.js"], {}),
    ])
    def test_a_relative_server_path_is_not_read_from_here(
            self, native_home, tmp_path, monkeypatch, args, fields):
        project = tmp_path / "project"
        _server_dist(project)
        marker = tmp_path / "ran"
        node = _stub_node(tmp_path, passes_if=f"touch {shlex.quote(str(marker))}")
        monkeypatch.chdir(project)
        _register(native_home / ".claude.json",
                  schist={"command": str(node), "args": args, **fields})

        assert _check().status == "SKIP"
        assert not marker.exists()

    def test_a_relative_script_under_an_absolute_cwd_is_checked(
            self, native_home, tmp_path):
        dist = _server_dist(tmp_path)
        _register(native_home / ".claude.json", schist={
            "command": str(_stub_node(tmp_path)), "args": ["index.js"],
            "cwd": str(dist)})

        assert _check().status == "PASS"

    # Both wrappers lead to the server's files: `bun` takes the script as an
    # argument, and the other one lies beside the build.
    @pytest.mark.parametrize("location", ["bin/bun", "server/run-server"])
    def test_a_wrapper_that_is_not_node_is_not_run(
            self, native_home, tmp_path, location):
        dist = _server_dist(tmp_path)
        marker = tmp_path / "ran"
        wrapper = tmp_path / location
        wrapper.parent.mkdir(exist_ok=True)
        wrapper.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n")
        wrapper.chmod(0o755)
        _register(native_home / ".claude.json",
                  schist=_entry(wrapper, dist))

        assert _check().status == "SKIP"
        assert not marker.exists()

    def test_skip_without_a_local_server(self, native_home, tmp_path):
        _register(native_home / ".claude.json",
                  schist=_entry(_stub_node(tmp_path), tmp_path / "gone"))

        assert _check().status == "SKIP"

    def test_a_config_inside_the_vault_is_not_run(self, native_home, tmp_path):
        vault = tmp_path / "vault"
        marker = tmp_path / "ran"
        node = _stub_node(tmp_path, passes_if=f"touch {shlex.quote(str(marker))}")
        _register(vault / ".claude" / "settings.json",
                  schist=_entry(node, _server_dist(tmp_path)))

        assert _check(str(vault)).status == "SKIP"
        assert not marker.exists()

    def test_the_built_server_loads_its_module(self, native_home):
        server = Path(__file__).resolve().parents[2] / "mcp-server"
        node = shutil.which("node")
        if not (node and (server / "dist" / "markdown-parser.js").is_file()
                and (server / "node_modules" / "better-sqlite3").is_dir()):
            pytest.skip("needs the built MCP server")
        # What this shell needs to load it goes into the entry, as a user would.
        env = ({"LD_LIBRARY_PATH": _SHELL_LIBRARY_PATH}
               if _SHELL_LIBRARY_PATH else {})
        _register(native_home / ".claude.json",
                  schist=_entry(node, server / "dist", env=env))

        result = _check()

        assert result.status == "PASS", result.message
