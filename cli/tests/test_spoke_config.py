# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for spoke configuration read/write."""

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
