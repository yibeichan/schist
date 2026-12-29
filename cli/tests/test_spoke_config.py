# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for spoke configuration read/write."""

import pytest

from schist.spoke_config import SpokeConfig, is_spoke, load_spoke_config, save_spoke_config


class TestSpokeConfigEncoding:
    """#837: the file is UTF-8 whatever the locale codec is."""

    def test_load_reads_a_utf8_file_under_an_ascii_locale(self, tmp_path, run_in_ascii_locale):
        vault = tmp_path / "vault"
        (vault / ".schist").mkdir(parents=True)
        (vault / ".schist" / "spoke.yaml").write_bytes(
            "hub: git@大学.jp:vault.git\nidentity: Björn\nscope: s\n".encode("utf-8")
        )
        out = run_in_ascii_locale(
            "import sys; from schist.spoke_config import load_spoke_config; "
            "c = load_spoke_config(sys.argv[1]); print(ascii((c.hub, c.identity)))",
            str(vault),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == ascii(("git@大学.jp:vault.git", "Björn"))

    def test_save_then_load_round_trips_non_ascii_under_an_ascii_locale(
        self, tmp_path, run_in_ascii_locale
    ):
        out = run_in_ascii_locale(
            "import sys; from schist.spoke_config import *; "
            "h = 'git@' + chr(0x5927) + '.jp:v.git'; i = 'Bj' + chr(0xf6) + 'rn'; "
            "save_spoke_config(sys.argv[1], SpokeConfig(hub=h, identity=i, scope='s')); "
            "c = load_spoke_config(sys.argv[1]); print(c.hub == h and c.identity == i)",
            str(tmp_path / "vault"),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "True"


class TestSpokeConfig:
    def test_roundtrip(self, tmp_path):
        vault = str(tmp_path / "vault")
        config = SpokeConfig(
            hub="git@pi.local:vault.git",
            identity="cluster-mario",
            scope="research/mario",
        )
        save_spoke_config(vault, config)
        loaded = load_spoke_config(vault)
        assert loaded.hub == config.hub
        assert loaded.identity == config.identity
        assert loaded.scope == config.scope
        assert loaded.scope_convention == "flat"

    def test_is_spoke_true(self, tmp_path):
        vault = str(tmp_path / "vault")
        config = SpokeConfig(hub="url", identity="id", scope="s")
        save_spoke_config(vault, config)
        assert is_spoke(vault) is True

    def test_is_spoke_false(self, tmp_path):
        vault = str(tmp_path / "vault")
        assert is_spoke(vault) is False

    def test_custom_scope_convention(self, tmp_path):
        vault = str(tmp_path / "vault")
        config = SpokeConfig(hub="url", identity="id", scope="s", scope_convention="flat")
        save_spoke_config(vault, config)
        loaded = load_spoke_config(vault)
        assert loaded.scope_convention == "flat"

    def test_subdirectory_scope_convention_roundtrip(self, tmp_path):
        """Backward-compat: existing spoke.yaml files using subdirectory
        must keep loading without warning. The default flipped to flat in
        spec 2026-05-24-flatten-spoke-dirs, but subdirectory is still a
        fully-supported value."""
        config = SpokeConfig(
            hub="url", identity="id", scope="s", scope_convention="subdirectory"
        )
        vault = str(tmp_path / "vault")
        save_spoke_config(vault, config)
        loaded = load_spoke_config(vault)
        assert loaded.scope_convention == "subdirectory"


class TestSpokeConfigThatIsNotUtf8:
    RAW = {
        "latin1": "hub: h\nidentity: Björn\nscope: s\n".encode("latin-1"),
        "utf16": "hub: h\nidentity: i\nscope: s\n".encode("utf-16"),
    }

    @pytest.fixture(params=["latin1", "utf16"])
    def vault(self, tmp_path, request):
        (tmp_path / ".schist").mkdir()
        (tmp_path / ".schist" / "spoke.yaml").write_bytes(self.RAW[request.param])
        return tmp_path

    def test_load_names_the_file(self, vault):
        from schist.spoke_config import SpokeConfigError
        with pytest.raises(SpokeConfigError, match="spoke.yaml: not UTF-8 text"):
            load_spoke_config(str(vault))

    def test_sync_pull_and_push_exit_1_with_one_line(self, vault, capsys):
        from argparse import Namespace

        from schist.sync import sync_pull, sync_push
        for fn in (sync_pull, sync_push):
            with pytest.raises(SystemExit) as exc:
                fn(Namespace(), str(vault), str(vault / "db"))
            assert exc.value.code == 1
            err = capsys.readouterr().err
            assert "not UTF-8 text" in err and "Traceback" not in err

    def test_write_guard_still_declines_quietly(self, vault):
        from schist.writable import check_writable
        (vault / "vault.yaml").write_text("vault_version: 1\nname: t\n", encoding="utf-8")
        assert check_writable(vault, "notes/a.md") is None


class TestMalformedConfig:
    """Every way spoke.yaml can be broken is one error line, not a traceback."""

    RAW = {
        "syntax": "hub: [unclosed\nidentity: i\n",
        "truncated": "hub: h\nidentity: \"al",
        "empty": "",
        "list": "- hub\n- identity\n",
        "scalar": "hub\n",
        "missing-hub": "identity: i\nscope: s\n",
        "missing-identity": "hub: h\nscope: s\n",
        "missing-scope": "hub: h\nidentity: i\n",
        "bad-date": "hub: 2020-13-01\n",
        "bad-bool": "hub: !!bool maybe\n",
    }

    @staticmethod
    def _write(tmp_path, text):
        (tmp_path / ".schist").mkdir()
        path = tmp_path / ".schist" / "spoke.yaml"
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    def _error_line(fn, vault, capsys, **options):
        from argparse import Namespace

        with pytest.raises(SystemExit) as exc:
            fn(Namespace(**options), str(vault), str(vault / "db"))
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert err.startswith("Error: ") and err.count("\n") == 1, err
        assert "spoke.yaml" in err
        return err

    @pytest.mark.parametrize("raw", RAW.values(), ids=RAW.keys())
    def test_sync_pull_and_push_exit_1_with_one_line(self, tmp_path, capsys, raw):
        from schist.sync import sync_pull, sync_push

        self._write(tmp_path, raw)
        for fn in (sync_pull, sync_push):
            self._error_line(fn, tmp_path, capsys)

    def test_unreadable_file(self, tmp_path, capsys, monkeypatch):
        from schist.sync import sync_pull, sync_push

        self._write(tmp_path, "hub: h\nidentity: i\nscope: s\n")

        def denied(path, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(path))

        # chmod does not stop root, so the failure is injected at open().
        monkeypatch.setattr("schist.spoke_config.open", denied, raising=False)
        for fn in (sync_pull, sync_push):
            assert "Permission denied" in self._error_line(fn, tmp_path, capsys)

    def test_error_names_the_missing_key(self, tmp_path, capsys):
        from schist.sync import sync_pull

        self._write(tmp_path, "hub: h\nscope: s\n")
        assert "missing required key 'identity'" in self._error_line(
            sync_pull, tmp_path, capsys)

    @pytest.mark.parametrize("scope", ["", "3", "[research]"])
    def test_push_refuses_a_scope_it_cannot_stage(self, tmp_path, capsys, scope):
        from schist.sync import sync_push

        self._write(tmp_path, f"hub: h\nidentity: i\nscope: {scope}\n")
        assert "'scope'" in self._error_line(sync_push, tmp_path, capsys)

    @pytest.mark.parametrize("identity", ["", "3"])
    def test_a_bad_scope_keeps_the_identity_write_check(self, tmp_path, identity):
        """Loading must not reject a value type: the write check reads only
        the identity and skips a config that fails to load."""
        from schist.writable import WritableError, check_writable

        self._write(tmp_path, f"hub: h\nidentity: {identity}\nscope:\n")
        (tmp_path / "vault.yaml").write_text(
            "name: t\nvault_version: 1\nscope_convention: subdirectory\n"
            "participants: [{name: alpha, type: spoke}]\n"
            "access: {alpha: {read: ['*'], write: [research]}}\n", encoding="utf-8")
        with pytest.raises(WritableError):
            check_writable(tmp_path, "research/a.md")
