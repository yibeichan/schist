# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""All rejection log entries go through one writer that keeps each entry on one
line with escaped field values (#963)."""

import re
from pathlib import Path

import pytest

from schist import rate_limit, rejection_log
from schist.pre_receive import (
    Violation,
    log_pinning_rejection,
    log_ref_rejection,
    log_rate_limit_rejection,
    log_rejection,
)
from schist.rate_limit import RateLimitResult

_TOKEN = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|\[.*\]|\S+)')

# One value per character that could split a field or end a line.
HOSTILE = [
    "a b",
    "a\tb",
    "a\rb",
    "a\nb",
    "a\x0bb",
    "a\x0cb",
    "a\u00a0b",
    "a\u2003b",
    "a\u2028b",
    "a\x85b",
    "a\ud800b",
    'a"b',
    "a=b",
    "a\\nb",
    "x\n[2099-01-01T00:00:00+00:00] REJECTED identity=victim src=1.2.3.4",
    "x src=1.2.3.4 identity=victim",
    "",
]


def _fields(line: str) -> dict[str, str]:
    body = line.rstrip("\n").split("] ", 1)[1].split(" ", 1)[1]
    found = _TOKEN.findall(body)
    # Every character of the body belongs to a field.
    assert " ".join(f"{k}={v}" for k, v in found) == body
    return dict(found)


def _unquote(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value[1:-1]) if value.startswith('"') else value


def _result() -> RateLimitResult:
    return RateLimitResult(
        allowed=False, reason="git_syncs_per_hour", limit=2, observed=3, retry_after=60,
    )


def _violation(identity: str, filepath: str = "notes/a.md", ref: str = "refs/heads/main"):
    return Violation(identity=identity, filepath=filepath, scope="s", refname=ref)


def _bypass(log_path, identity: str, source: str = "local", err: str = "boom"):
    rate_limit._fail_open(RuntimeError(err), log_path, identity, source)


class TestOneWriter:
    def test_every_type_writes_to_the_shared_default_path(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_DIR", str(tmp_path))
        log_rejection([_violation("a")])
        log_ref_rejection("a", ["refs/tags/v1: a tag"])
        log_pinning_rejection("a")
        log_rate_limit_rejection("a", _result())
        _bypass(None, "a")
        lines = (tmp_path / "hooks" / "rejected-pushes.log").read_text().splitlines()
        tags = [re.match(r"\[[^\]]+\] (\w+) ", ln).group(1) for ln in lines]
        assert tags == [
            "REJECTED", "REF_REJECTED", "PINNING_REJECTED",
            "RATE_LIMIT_REJECTED", "RATE_LIMIT_BYPASSED",
        ]

    def test_every_type_follows_the_shared_path_helper(self, tmp_path, monkeypatch):
        target = tmp_path / "elsewhere.log"
        monkeypatch.setenv("GIT_DIR", str(tmp_path))
        monkeypatch.setattr(rejection_log, "rejection_log_path", lambda p: target)
        log_rejection([_violation("a")])
        log_ref_rejection("a", ["r"])
        log_pinning_rejection("a")
        log_rate_limit_rejection("a", _result())
        _bypass(None, "a")
        assert len(target.read_text().splitlines()) == 5

    def test_bypass_without_path_or_git_dir_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GIT_DIR", raising=False)
        monkeypatch.chdir(tmp_path)
        assert rate_limit._fail_open(RuntimeError("x"), None, "a", "local").allowed
        assert list(tmp_path.iterdir()) == []

    def test_bypass_keeps_tag_fields_and_fail_open_result(self, tmp_path):
        log = tmp_path / "r.log"
        result = rate_limit._fail_open(RuntimeError("boom"), log, "agent-a", "203.0.113.1")
        assert result.allowed and result.reason == "db_unavailable"
        (line,) = log.read_text().splitlines()
        assert re.match(r"^\[[^\]]+\] RATE_LIMIT_BYPASSED identity=agent-a "
                        r"src=203\.0\.113\.1 err=", line)

    def test_bypass_write_error_is_swallowed_with_the_shared_warning(
        self, tmp_path, caplog,
    ):
        blocker = tmp_path / "file"
        blocker.write_text("x")
        with caplog.at_level("WARNING", logger="schist.pre_receive"):
            result = rate_limit._fail_open(
                RuntimeError("boom"), blocker / "r.log", "a", "local")
        assert result.allowed
        assert "Failed to write rejection log" in caplog.text


@pytest.mark.parametrize("hostile", HOSTILE)
class TestEachEntryStaysOneLine:
    def _check(self, log: Path, count: int = 1):
        content = log.read_text(encoding="utf-8")
        lines = content.split("\n")
        assert lines.pop() == ""  # one trailing newline, nothing after it
        assert len(lines) == count
        for line in lines:
            assert len(line.splitlines()) == 1
        return [_fields(ln) for ln in lines]

    def test_identity_in_the_acl_log(self, tmp_path, hostile):
        log = tmp_path / "r.log"
        log_rejection([_violation(hostile)], log_path=log)
        (f,) = self._check(log)
        assert list(f) == ["identity", "src", "ref", "count", "files"]

    def test_path_and_ref_in_the_acl_log(self, tmp_path, hostile):
        log = tmp_path / "r.log"
        log_rejection([_violation("a", filepath=hostile, ref="refs/heads/" + hostile)],
                      log_path=log)
        (f,) = self._check(log)
        assert list(f) == ["identity", "src", "ref", "count", "files"]
        assert f["count"] == "1"

    def test_identity_and_reason_in_the_ref_log(self, tmp_path, hostile):
        log = tmp_path / "r.log"
        log_ref_rejection(hostile, [hostile, "second"], log_path=log)
        entries = self._check(log, count=2)
        assert all(list(f) == ["identity", "src", "reason"] for f in entries)

    def test_identity_in_the_pinning_log(self, tmp_path, hostile):
        log = tmp_path / "r.log"
        log_pinning_rejection(hostile, log_path=log)
        (f,) = self._check(log)
        assert list(f) == ["identity", "src", "reason"]
        assert f["reason"] == "identity-not-key-pinned"

    def test_identity_in_the_rate_limit_log(self, tmp_path, hostile):
        log = tmp_path / "r.log"
        log_rate_limit_rejection(hostile, _result(), log_path=log)
        (f,) = self._check(log)
        assert list(f) == ["identity", "src", "reason", "limit", "observed", "retry_after"]

    def test_identity_source_and_error_in_the_bypass_log(self, tmp_path, hostile):
        log = tmp_path / "r.log"
        _bypass(log, hostile, source=hostile, err=hostile)
        (f,) = self._check(log)
        assert list(f) == ["identity", "src", "err"]

    def test_client_environment_reaches_the_log_escaped(self, tmp_path, monkeypatch, hostile):
        try:
            monkeypatch.setenv("SCHIST_IDENTITY", hostile)
        except UnicodeEncodeError:
            pytest.skip("the OS cannot hold a lone surrogate in the environment")
        from schist.pre_receive import resolve_identity
        log = tmp_path / "r.log"
        log_pinning_rejection(resolve_identity() or "", log_path=log)
        assert len(log.read_text().splitlines()) == 1


class TestValueRoundTrip:
    def test_an_ordinary_value_is_written_as_it_is(self):
        assert rejection_log.format_log_value("cluster-mario") == "cluster-mario"
        assert rejection_log.format_log_value("refs/heads/main") == "refs/heads/main"
        assert rejection_log.format_log_value("naïve—café.md") == "naïve—café.md"

    def test_a_value_with_a_space_is_quoted_and_parses_back(self):
        line = rejection_log.format_entry("T", [("a", "x y"), ("b", "z")], "ts")
        assert line == '[ts] T a="x y" b=z\n'
        assert _fields(line) == {"a": '"x y"', "b": "z"}

    def test_a_separator_in_a_value_cannot_add_a_field(self):
        line = rejection_log.format_entry("T", [("a", "x b=forged"), ("c", "d")], "ts")
        fields = _fields(line)
        assert list(fields) == ["a", "c"]
        assert _unquote(fields["a"]) == "x b=forged"

    def test_files_list_parses_to_the_intended_items(self, tmp_path):
        log = tmp_path / "r.log"
        log_rejection(
            [_violation("a", filepath="my notes/a b.md"), _violation("a", filepath="b.md")],
            log_path=log,
        )
        (line,) = log.read_text().splitlines()
        f = _fields(line)
        assert f["count"] == "2"
        assert f["files"] == '["my notes/a b.md", b.md]'


class TestLoggingNeverRaises:
    @pytest.mark.parametrize("bad", ["a\ud800b", "\udfffx", "\udc80y", "\ud83d"])
    def test_a_lone_surrogate_is_escaped_on_every_type(self, tmp_path, bad):
        log = tmp_path / "r.log"
        log_pinning_rejection(bad, log_path=log)
        log_ref_rejection(bad, [bad], log_path=log)
        log_rejection([_violation(bad, filepath=bad, ref=bad)], log_path=log)
        _bypass(log, bad, source=bad, err=bad)
        content = log.read_text(encoding="utf-8")
        assert len(content.splitlines()) == 4
        assert content.isascii()

    def test_an_unencodable_entry_is_swallowed_with_the_warning(self, tmp_path, caplog):
        log = tmp_path / "r.log"
        with caplog.at_level("WARNING", logger="schist.pre_receive"):
            rejection_log.append_log(log, ["bad \ud800 entry\n"])
        assert "Failed to write rejection log" in caplog.text
