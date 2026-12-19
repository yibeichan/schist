# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for authorized_keys identity pinning (hub_keys.py, #502)."""

from __future__ import annotations

import base64
import shutil
from types import SimpleNamespace

import pytest

from schist.hub_admin import HubAdminError
from schist.hub_keys import (
    KeyEntry,
    cmd_key_add,
    cmd_key_list,
    cmd_key_remove,
    key_add,
    key_remove,
    parse_authorized_keys,
    parse_public_key,
    pinned_options,
)

# Syntactically valid base64 blobs (content is irrelevant to the parser).
BLOB_A = base64.b64encode(b"key-material-a").decode()
BLOB_B = base64.b64encode(b"key-material-b").decode()

KEY_A = f"ssh-ed25519 {BLOB_A} alice@laptop"
KEY_B = f"ssh-rsa {BLOB_B} bob@hpc"


class TestParseAuthorizedKeys:
    def test_bare_key(self):
        entries = parse_authorized_keys(KEY_A + "\n")
        assert len(entries) == 1
        e = entries[0]
        assert (e.options, e.keytype, e.blob, e.comment) == (
            None, "ssh-ed25519", BLOB_A, "alice@laptop")

    def test_comments_and_blanks_skipped(self):
        text = f"# a comment\n\n{KEY_A}\n   \n# another\n{KEY_B}\n"
        entries = parse_authorized_keys(text)
        assert [e.line_no for e in entries] == [3, 6]

    def test_options_with_quoted_comma(self):
        line = f'restrict,command="schist-shell pi",no-pty {KEY_A}'
        e = parse_authorized_keys(line)[0]
        assert e.options == 'restrict,command="schist-shell pi",no-pty'
        assert e.keytype == "ssh-ed25519"
        assert e.pinned_identity == "pi"

    def test_command_with_space_inside_quotes(self):
        line = f'command="schist-shell pi",restrict {KEY_A}'
        e = parse_authorized_keys(line)[0]
        assert e.blob == BLOB_A
        assert e.pinned_identity == "pi"

    def test_absolute_path_wrapper_still_pinned(self):
        line = f'restrict,command="/usr/local/bin/schist-shell hpc" {KEY_B}'
        assert parse_authorized_keys(line)[0].pinned_identity == "hpc"

    def test_non_schist_command_is_unpinned(self):
        line = f'command="/usr/bin/false" {KEY_A}'
        assert parse_authorized_keys(line)[0].pinned_identity is None

    def test_lookalike_command_is_unpinned(self):
        # A command merely mentioning schist-shell in an argument must not
        # count as a pin.
        line = f'command="echo schist-shellish pi" {KEY_A}'
        assert parse_authorized_keys(line)[0].pinned_identity is None

    def test_garbage_line_skipped(self):
        assert parse_authorized_keys("not a key at all\n") == []

    def test_sk_keytype(self):
        line = f"sk-ssh-ed25519@openssh.com {BLOB_A} yubikey"
        assert parse_authorized_keys(line)[0].keytype == "sk-ssh-ed25519@openssh.com"


class TestParsePublicKey:
    def test_bare_line(self):
        assert parse_public_key(KEY_A) == ("ssh-ed25519", BLOB_A, "alice@laptop")

    def test_strips_existing_options(self):
        line = f'command="old",no-pty {KEY_A}'
        assert parse_public_key(line) == ("ssh-ed25519", BLOB_A, "alice@laptop")

    def test_rejects_garbage(self):
        with pytest.raises(HubAdminError, match="could not parse"):
            parse_public_key("hello world")

    def test_rejects_multiple_keys(self):
        with pytest.raises(HubAdminError, match="could not parse"):
            parse_public_key(f"{KEY_A}\n{KEY_B}")

    def test_rejects_bad_base64(self):
        with pytest.raises(HubAdminError, match="base64"):
            parse_public_key("ssh-ed25519 !!!notbase64!!! c")


class TestKeyAdd:
    def test_add_to_empty(self):
        text, action = key_add("", "alpha", KEY_A)
        assert action == "added"
        e = parse_authorized_keys(text)[0]
        assert e.pinned_identity == "alpha"
        assert e.options == pinned_options("alpha")
        assert e.comment == "alice@laptop"

    def test_repin_same_blob_replaces_line(self):
        text, _ = key_add("", "alpha", KEY_A)
        text, action = key_add(text, "beta", KEY_A)
        assert action == "repinned"
        entries = parse_authorized_keys(text)
        assert len(entries) == 1
        assert entries[0].pinned_identity == "beta"

    def test_repin_replaces_handwritten_options(self):
        text = f'no-pty,command="something-else" {KEY_A}\n'
        text, action = key_add(text, "alpha", KEY_A)
        assert action == "repinned"
        assert parse_authorized_keys(text)[0].options == pinned_options("alpha")

    def test_add_preserves_unrelated_lines(self):
        original = f"# comment\n{KEY_B}\n"
        text, _ = key_add(original, "alpha", KEY_A)
        assert text.startswith("# comment\n")
        assert len(parse_authorized_keys(text)) == 2

    def test_repin_collapses_duplicate_blob_lines(self):
        # sshd uses the first matching key line, so a stale duplicate could
        # shadow the re-pin — key_add must drop every other line with the blob.
        text = f"{KEY_A}\n{KEY_B}\n{KEY_A}\n"
        text, action = key_add(text, "alpha", KEY_A)
        assert action == "repinned"
        entries = parse_authorized_keys(text)
        assert [e.blob for e in entries] == [BLOB_A, BLOB_B]
        assert entries[0].pinned_identity == "alpha"

    def test_invalid_identity_rejected(self):
        with pytest.raises(HubAdminError, match="invalid participant name"):
            key_add("", "Not-Valid", KEY_A)


class TestKeyRemove:
    def test_remove_pinned(self):
        text, _ = key_add("", "alpha", KEY_A)
        text, _ = key_add(text, "beta", KEY_B)
        text, removed = key_remove(text, "alpha")
        assert removed == 1
        entries = parse_authorized_keys(text)
        assert [e.pinned_identity for e in entries] == ["beta"]

    def test_remove_leaves_unpinned_keys(self):
        text = KEY_A + "\n"
        new_text, removed = key_remove(text, "alpha")
        assert removed == 0
        assert new_text == text

    def test_remove_multiple_keys_same_identity(self):
        text, _ = key_add("", "alpha", KEY_A)
        text, _ = key_add(text, "alpha", KEY_B)
        text, removed = key_remove(text, "alpha")
        assert removed == 2
        assert parse_authorized_keys(text) == []


class TestFingerprint:
    def test_matches_sha256_shape(self):
        e = KeyEntry(None, "ssh-ed25519", BLOB_A, "", 1)
        assert e.fingerprint.startswith("SHA256:")
        assert not e.fingerprint.endswith("=")

    def test_invalid_blob(self):
        e = KeyEntry(None, "ssh-ed25519", "!!!", "", 1)
        assert e.fingerprint == "(invalid base64)"


needs_git = pytest.mark.skipif(shutil.which("git") is None,
                               reason="git not available")


@needs_git
class TestCmdLayer:
    """cmd_* wrappers against a real bare hub (participants: alpha, beta)."""

    @pytest.fixture()
    def hub(self, tmp_path):
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="test-vault", participant=["alpha", "beta"]),
                 str(hub))
        return hub

    @pytest.fixture()
    def ak(self, tmp_path):
        return tmp_path / "authorized_keys"

    def test_add_list_remove_roundtrip(self, hub, ak, capsys):
        cmd_key_add(SimpleNamespace(participant="alpha", key=KEY_A, key_file=None,
                                    hub_path=str(hub), authorized_keys=str(ak)))
        assert "added" in capsys.readouterr().out
        assert (ak.stat().st_mode & 0o777) == 0o600

        cmd_key_list(SimpleNamespace(hub_path=str(hub), authorized_keys=str(ak)))
        out = capsys.readouterr().out
        assert "alpha" in out and "SHA256:" in out

        cmd_key_remove(SimpleNamespace(participant="alpha", authorized_keys=str(ak)))
        assert "Removed 1" in capsys.readouterr().out
        assert parse_authorized_keys(ak.read_text()) == []

    def test_add_unknown_participant_rejected(self, hub, ak):
        with pytest.raises(HubAdminError, match="unknown participant"):
            cmd_key_add(SimpleNamespace(participant="mallory", key=KEY_A,
                                        key_file=None, hub_path=str(hub),
                                        authorized_keys=str(ak)))
        assert not ak.exists()

    def test_add_from_key_file(self, hub, ak, tmp_path, capsys):
        pub = tmp_path / "id_ed25519.pub"
        pub.write_text(KEY_A + "\n")
        cmd_key_add(SimpleNamespace(participant="beta", key=None,
                                    key_file=str(pub), hub_path=str(hub),
                                    authorized_keys=str(ak)))
        assert parse_authorized_keys(ak.read_text())[0].pinned_identity == "beta"

    def test_list_flags_pin_not_in_vault(self, hub, ak, capsys):
        text, _ = key_add("", "ghost", KEY_A)
        ak.write_text(text)
        cmd_key_list(SimpleNamespace(hub_path=str(hub), authorized_keys=str(ak)))
        assert "NOT IN vault.yaml" in capsys.readouterr().out

    def test_remove_missing_is_noop(self, ak, capsys):
        ak.write_text(KEY_A + "\n")
        cmd_key_remove(SimpleNamespace(participant="alpha", authorized_keys=str(ak)))
        assert "no change" in capsys.readouterr().out


class TestRepoBinding:
    """Repo confinement baked into the forced command (#502 hardening)."""

    def test_pinned_options_with_repo_always_quotes(self):
        # Unquoted, a path containing ` or $ would be EXPANDED by the login
        # shell running the forced command — always single-quote (#514).
        assert (pinned_options("alpha", "/srv/git/vault.git")
                == 'restrict,command="schist-shell alpha \'/srv/git/vault.git\'"')

    def test_pinned_options_rejects_control_chars(self):
        # authorized_keys is line-based: an embedded newline would terminate
        # the entry and start a new attacker-shaped key line (#514).
        for bad in ("/srv/git/x\ny.git", "/srv/git/x\ty.git", "/srv/git/x\x7fy.git"):
            with pytest.raises(HubAdminError, match="control characters"):
                pinned_options("alpha", bad)

    def test_pinned_options_backtick_and_dollar_are_inert_quoted(self):
        opts = pinned_options("alpha", "/srv/git/`evil`$X.git")
        assert opts == 'restrict,command="schist-shell alpha \'/srv/git/`evil`$X.git\'"'

    def test_pinned_options_repo_with_space_is_shell_quoted(self):
        opts = pinned_options("alpha", "/srv/git/my vault.git")
        assert opts == 'restrict,command="schist-shell alpha \'/srv/git/my vault.git\'"'

    def test_pinned_options_rejects_double_quote_in_repo(self):
        with pytest.raises(HubAdminError, match="quote/backslash"):
            pinned_options("alpha", '/srv/"x".git')

    def test_key_add_with_repo_still_pins_identity(self):
        text, _ = key_add("", "alpha", KEY_A, repo="/srv/git/vault.git")
        e = parse_authorized_keys(text)[0]
        assert e.pinned_identity == "alpha"
        assert "/srv/git/vault.git" in e.options

    def test_cmd_add_bakes_hub_path(self, tmp_path):
        import shutil
        if shutil.which("git") is None:
            pytest.skip("git not available")
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="v", participant=["alpha"]), str(hub))
        ak = tmp_path / "ak"
        cmd_key_add(SimpleNamespace(participant="alpha", key=KEY_A, key_file=None,
                                    hub_path=str(hub), authorized_keys=str(ak)))
        e = parse_authorized_keys(ak.read_text())[0]
        assert e.pinned_identity == "alpha"
        assert str(hub.resolve()) in e.options

    def test_cmd_add_any_repo_skips_baking(self, tmp_path):
        import shutil
        if shutil.which("git") is None:
            pytest.skip("git not available")
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="v", participant=["alpha"]), str(hub))
        ak = tmp_path / "ak"
        cmd_key_add(SimpleNamespace(participant="alpha", key=KEY_A, key_file=None,
                                    hub_path=str(hub), authorized_keys=str(ak),
                                    any_repo=True))
        e = parse_authorized_keys(ak.read_text())[0]
        assert e.options == pinned_options("alpha")


def _run_in_ascii_locale(code: str, *argv: str):
    """Run a snippet in a child interpreter whose locale codec is ASCII, so a
    bare open() or read_text() fails on non-ASCII text whatever the test
    runner's own locale is. Keep the snippet ASCII: build text with chr()."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {
        "PATH": os.environ["PATH"],
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONUTF8": "0",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.run(
        [sys.executable, "-c", code, *argv],
        env=env, capture_output=True, text=True, encoding="utf-8",
    )


class TestAuthorizedKeysEncoding:
    """#937: authorized_keys and key files are UTF-8 whatever the locale codec is."""

    COMMENT = "Bj\u00f6rn@laptop"

    def test_read_and_write_non_ascii_under_an_ascii_locale(self, tmp_path):
        ak = tmp_path / "authorized_keys"
        ak.write_bytes(f"ssh-ed25519 {BLOB_A} {self.COMMENT}\n".encode("utf-8"))
        out = _run_in_ascii_locale(
            "import sys; from pathlib import Path; "
            "from schist.hub_keys import _read_authorized_keys as r, "
            "_write_authorized_keys as w; "
            "p = Path(sys.argv[1]); t = r(p); w(p, t + 'ssh-rsa x ' + chr(0xe9) + chr(10)); "
            "print(ascii(r(p)))",
            str(ak),
        )
        assert out.returncode == 0, out.stderr
        assert ak.read_bytes() == (
            f"ssh-ed25519 {BLOB_A} {self.COMMENT}\nssh-rsa x \u00e9\n".encode("utf-8")
        )

    def test_write_keeps_mode_0600_under_an_ascii_locale(self, tmp_path):
        ak = tmp_path / "authorized_keys"
        ak.write_text("old\n", encoding="utf-8")
        ak.chmod(0o644)
        out = _run_in_ascii_locale(
            "import sys; from pathlib import Path; "
            "from schist.hub_keys import _write_authorized_keys as w; "
            "w(Path(sys.argv[1]), 'k ' + chr(0xe9) + chr(10))",
            str(ak),
        )
        assert out.returncode == 0, out.stderr
        assert (ak.stat().st_mode & 0o777) == 0o600
        assert sorted(p.name for p in tmp_path.iterdir()) == ["authorized_keys"]

    def test_key_file_with_non_ascii_comment_under_an_ascii_locale(self, tmp_path):
        from schist.sync import init_hub
        kf = tmp_path / "id.pub"
        kf.write_bytes(f"ssh-ed25519 {BLOB_A} {self.COMMENT}\n".encode("utf-8"))
        hub = tmp_path / "hub.git"
        ak = tmp_path / "authorized_keys"
        # Built here: init_hub's own locale handling is not under test.
        init_hub(SimpleNamespace(name="v", participant=["alpha"]), str(hub))
        out = _run_in_ascii_locale(
            "import sys; from types import SimpleNamespace as N; "
            "from schist.hub_keys import cmd_key_add; "
            "cmd_key_add(N(participant='alpha', key=None, key_file=sys.argv[2], "
            "hub_path=sys.argv[1], authorized_keys=sys.argv[3]))",
            str(hub), str(kf), str(ak),
        )
        assert out.returncode == 0, out.stderr
        assert self.COMMENT in ak.read_text(encoding="utf-8")

    @pytest.mark.parametrize("raw", [
        f"ssh-ed25519 {BLOB_A} Bj\u00f6rn\n".encode("latin-1"),
        f"ssh-ed25519 {BLOB_A} x\n".encode("utf-16"),
    ])
    def test_a_non_utf8_authorized_keys_is_refused_and_left_alone(self, tmp_path, raw):
        from schist.hub_keys import _read_authorized_keys
        ak = tmp_path / "authorized_keys"
        ak.write_bytes(raw)
        with pytest.raises(HubAdminError, match="authorized_keys.*not UTF-8"):
            _read_authorized_keys(ak)
        assert ak.read_bytes() == raw


class TestLinesAreNewlineDelimited:
    """authorized_keys lines are split on newlines only, as sshd reads them."""

    ODD = ["\r", "\u0085", "\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]

    @pytest.mark.parametrize("sep", ODD)
    def test_one_sshd_line_stays_one_line_through_remove_and_add(self, sep):
        odd = f"ssh-ed25519 {BLOB_A} c{sep}ssh-ed25519 {BLOB_B} x"
        pinned_b = (
            f'restrict,command="schist-shell bob" ssh-rsa {BLOB_B} bob@hpc'
        )
        text = f"{odd}\n{pinned_b}\n"
        assert len(parse_authorized_keys(text)) == 2
        # Removing another participant's key leaves the odd line byte-identical.
        new, n = key_remove(text, "bob")
        assert (new, n) == (f"{odd}\n", 1)
        # Adding an unrelated key keeps it too.
        added, action = key_add(text, "alice", f"ssh-ed25519 {base64.b64encode(b'c').decode()}")
        assert action == "added" and added.split("\n")[0] == odd

    PINNED_B = f'restrict,command="schist-shell bob" ssh-rsa {BLOB_B} bob@hpc'

    def test_crlf_file_round_trips_byte_identical(self):
        text = f"{KEY_A}\r\n# note\r\n{self.PINNED_B}\r\n"
        new, n = key_remove(text, "bob")
        assert (new, n) == (f"{KEY_A}\r\n# note\r\n", 1)
        keep = f'restrict,command="schist-shell carol" ssh-ed25519 {BLOB_A} c\r\n'
        added, _ = key_add(keep, "alice", f"ssh-ed25519 {base64.b64encode(b'c').decode()}")
        assert added.startswith(keep)

    def test_crlf_line_without_a_comment_is_repinned_not_duplicated(self, capsys):
        bare = f"ssh-ed25519 {BLOB_A}"
        other = f"{self.PINNED_B}\r\n"
        text = f"{bare}\r\n{other}"
        entries = parse_authorized_keys(text)
        assert entries[0].blob == BLOB_A and entries[0].fingerprint.startswith("SHA256:")
        new, action = key_add(text, "alice", bare)
        assert action == "repinned" and new.count(BLOB_A) == 1
        assert new.endswith(other)
        assert new.split("\n")[0].startswith('restrict,command="schist-shell alice"')

    def test_lone_cr_stays_inside_its_line_on_disk(self, tmp_path):
        # read_text() would translate the CR to LF and split the line.
        from schist.hub_keys import _read_authorized_keys, _write_authorized_keys
        ak = tmp_path / "authorized_keys"
        raw = f"ssh-ed25519 {BLOB_A} c\rssh-ed25519 {BLOB_B} x\r\n{self.PINNED_B}\n"
        ak.write_bytes(raw.encode("utf-8"))
        text = _read_authorized_keys(ak)
        assert text == raw
        new, n = key_remove(text, "bob")
        _write_authorized_keys(ak, new)
        assert (n, ak.read_bytes()) == (
            1, f"ssh-ed25519 {BLOB_A} c\rssh-ed25519 {BLOB_B} x\r\n".encode("utf-8"))
        assert len(parse_authorized_keys(new)) == 1

    @pytest.mark.parametrize("bad", [
        "\r", "\x00", "\x0b", "\x0c", "\x1b", "\x1c", "\x7f", "\u0080", "\u0085", "\u009f",
        "\u2028", "\u2029",
    ])
    def test_key_with_a_control_character_is_refused(self, bad):
        for key in (f"ssh-ed25519 {BLOB_A} c{bad}ssh-ed25519 {BLOB_B} evil",
                    f"ssh-ed25519 {BLOB_A}{bad}evil"):
            with pytest.raises(HubAdminError, match="control character"):
                key_add("", "alice", key)

    def test_key_with_an_inner_newline_is_refused(self):
        with pytest.raises(HubAdminError, match="could not parse"):
            key_add("", "alice", f"ssh-ed25519 {BLOB_A} c\nfoo")

    def test_key_file_style_trailing_newline_is_accepted(self):
        new, action = key_add("", "alice", KEY_A + "\r\n")
        assert action == "added" and new.count("\n") == 1

    def test_blob_followed_by_vertical_tab_is_not_a_valid_key(self):
        entries = parse_authorized_keys(f"ssh-ed25519 {BLOB_A}\x0bevil\n")
        assert [e.blob for e in entries] != [BLOB_A]
        with pytest.raises(HubAdminError):
            parse_public_key(f"ssh-ed25519 {BLOB_A}\x0bevil")

    def test_fields_split_on_space_and_tab_only(self):
        entries = parse_authorized_keys(f"ssh-ed25519\t{BLOB_A}\t  c d\n")
        assert (entries[0].blob, entries[0].comment) == (BLOB_A, "c d")
        nb = "\u00a0"
        assert parse_authorized_keys(f"ssh-ed25519{nb}{BLOB_A} c\n") == []


class TestNonUtf8Refusal:
    @pytest.fixture()
    def hub(self, tmp_path):
        from schist.sync import init_hub
        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="test-vault", participant=["alpha"]), str(hub))
        return hub

    def test_add_and_remove_leave_a_latin1_file_byte_identical(self, hub, tmp_path):
        ak = tmp_path / "authorized_keys"
        raw = f"ssh-ed25519 {BLOB_A} Bj\u00f6rn\n".encode("latin-1")
        ak.write_bytes(raw)
        with pytest.raises(HubAdminError, match="not UTF-8"):
            cmd_key_add(SimpleNamespace(participant="alpha", key=KEY_B, key_file=None,
                                        hub_path=str(hub), authorized_keys=str(ak)))
        assert ak.read_bytes() == raw
        with pytest.raises(HubAdminError, match="not UTF-8"):
            cmd_key_remove(SimpleNamespace(participant="alpha", authorized_keys=str(ak)))
        assert ak.read_bytes() == raw

    def test_a_non_utf8_key_file_is_refused(self, hub, tmp_path):
        kf = tmp_path / "id.pub"
        kf.write_bytes(f"ssh-ed25519 {BLOB_A} Bj\u00f6rn\n".encode("latin-1"))
        ak = tmp_path / "authorized_keys"
        with pytest.raises(HubAdminError, match="key file.*not UTF-8"):
            cmd_key_add(SimpleNamespace(participant="alpha", key=None, key_file=str(kf),
                                        hub_path=str(hub), authorized_keys=str(ak)))
        assert not ak.exists()

    def _add_key_under_ascii_locale(self, hub, ak, key):
        return _run_in_ascii_locale(
            "import sys; from types import SimpleNamespace as N; "
            "from schist.hub_keys import cmd_key_add; "
            "from schist.hub_admin import HubAdminError; "
            "k = sys.argv[3]\nif k.startswith('@'): k = k[1:]\n"
            "try:\n cmd_key_add(N(participant='alpha', key=k, key_file=None, "
            "hub_path=sys.argv[1], authorized_keys=sys.argv[2]))\n"
            "except HubAdminError as e:\n print('ERR', e); sys.exit(3)",
            str(hub), str(ak), key,
        )

    def test_key_argument_with_non_ascii_comment_under_an_ascii_locale(self, hub, tmp_path):
        ak = tmp_path / "authorized_keys"
        out = self._add_key_under_ascii_locale(
            hub, ak, f"ssh-ed25519 {BLOB_A} Bj\u00f6rn@laptop")
        assert out.returncode == 0, out.stderr
        assert "Bj\u00f6rn@laptop" in ak.read_text(encoding="utf-8")

    def test_key_argument_that_is_not_utf8_is_refused_under_an_ascii_locale(self, hub, tmp_path):
        ak = tmp_path / "authorized_keys"
        out = self._add_key_under_ascii_locale(
            hub, ak, f"ssh-ed25519 {BLOB_A} Bj\u00f6rn".encode("latin-1"))
        assert out.returncode == 3, out.stderr
        assert "ERR --key is not valid UTF-8 text" in out.stdout
        assert not ak.exists()


class TestKeyOutputEncoding:
    """#991: key commands must not abort when stdout cannot encode a character."""

    COMMENT = "caf\u00e9"

    def _run_cli(self, *args, encoding="ascii"):
        import os
        import subprocess
        import sys
        from pathlib import Path

        # LC_ALL=C alone does not reproduce: Python 3.7+ coerces a C locale to
        # UTF-8, so coercion and UTF-8 mode are switched off and stdout is
        # pinned to the requested encoding.
        env = {
            "PATH": os.environ["PATH"],
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": encoding,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        return subprocess.run(
            [sys.executable, "-m", "schist", "hub", "key", *args],
            env=env, capture_output=True,
        )

    def _write_ak(self, directory, identity="alpha"):
        directory.mkdir(exist_ok=True)
        ak = directory / "authorized_keys"
        line = (
            pinned_options(identity)
            + f" ssh-ed25519 {BLOB_A} {self.COMMENT}\n"
        )
        ak.write_bytes(line.encode("utf-8"))
        return ak

    def test_list_escapes_unencodable_comment(self, tmp_path):
        ak = self._write_ak(tmp_path)
        before = ak.read_bytes()
        res = self._run_cli("list", "--authorized-keys", str(ak))
        assert res.returncode == 0, res.stderr
        out = res.stdout.decode("ascii")
        assert "alpha" in out and "caf\\xe9" in out
        assert ak.read_bytes() == before

    def test_list_output_is_unchanged_when_stdout_can_encode(self, tmp_path):
        ak = self._write_ak(tmp_path)
        res = self._run_cli("list", "--authorized-keys", str(ak), encoding="utf-8")
        assert res.returncode == 0, res.stderr
        assert self.COMMENT in res.stdout.decode("utf-8")

    def test_remove_message_escapes_unencodable_path(self, tmp_path):
        ak = self._write_ak(tmp_path / "caf\u00e9")
        res = self._run_cli("remove", "alpha", "--authorized-keys", str(ak))
        assert res.returncode == 0, res.stderr
        assert "caf\\" in res.stdout.decode("ascii")  # escaped, not aborted
        assert BLOB_A not in ak.read_text(encoding="utf-8")

    def test_no_match_message_escapes_unencodable_identity(self, tmp_path):
        ak = self._write_ak(tmp_path)
        res = self._run_cli("remove", "r\u00e9my", "--authorized-keys", str(ak))
        assert res.returncode == 0, res.stderr
        assert "No keys pinned to" in res.stdout.decode("ascii")
        assert BLOB_A in ak.read_text(encoding="utf-8")

    @needs_git
    def test_add_message_escapes_unencodable_path(self, tmp_path):
        from schist.sync import init_hub

        hub = tmp_path / "hub.git"
        init_hub(SimpleNamespace(name="test-vault", participant=["alpha"]), str(hub))
        ak_dir = tmp_path / "caf\u00e9"
        ak_dir.mkdir()
        ak = ak_dir / "authorized_keys"
        res = self._run_cli(
            "add", "alpha", "--key", KEY_A,
            "--hub-path", str(hub), "--authorized-keys", str(ak),
        )
        assert res.returncode == 0, res.stderr
        assert "pinned to 'alpha'" in res.stdout.decode("ascii")
        assert BLOB_A in ak.read_text(encoding="utf-8")
