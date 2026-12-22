# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Which modules a CLI invocation loads."""

import subprocess
import sys

from schist.spoke_config import SpokeConfig, save_spoke_config

from .test_pull_autostash import _git, _hub_and_two_clones, _remote_commit


def test_sync_does_not_import_other_command_modules(tmp_path):
    # The MCP server spawns `sync` after writes and before reads, so it must
    # not pay for modules it does not use. A fresh interpreter, because this
    # one has them all loaded. A non-spoke directory reaches sync_pull and
    # stops there.
    code = (
        "import sys\n"
        "sys.argv = ['schist', '--vault', sys.argv[1], 'sync', 'pull']\n"
        "from schist.__main__ import main\n"
        "try:\n"
        "    main()\n"
        "except SystemExit as e:\n"
        "    code = e.code\n"
        "unused = ('schist.commands', 'schist.doctor', 'schist.study')\n"
        "print(code, sorted(n for n in unused if n in sys.modules))\n"
    )
    r = subprocess.run([sys.executable, "-c", code, str(tmp_path)], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True)
    assert "not a spoke vault" in r.stderr, r.stdout + r.stderr
    assert r.stdout.strip().splitlines()[-1] == "1 []", r.stdout + r.stderr


def test_sync_pull_with_a_missing_module_fails_before_fetching(tmp_path):
    # The index rebuild runs after the rebase. A module it needs must be found
    # missing while the repository is still untouched.
    other, spoke = _hub_and_two_clones(tmp_path)
    save_spoke_config(str(spoke), SpokeConfig(
        hub=str(tmp_path / "hub.git"), identity="spoke", scope="global"))
    _remote_commit(other, "shared.md", "from the hub\n")
    refs = ("rev-parse", "HEAD", "refs/remotes/origin/main")
    before = _git(spoke, *refs).stdout
    code = (
        "import sys\n"
        "sys.modules['frontmatter'] = None\n"
        "sys.argv = ['schist', '--vault', sys.argv[1], 'sync', 'pull']\n"
        "from schist.__main__ import main\n"
        "main()\n"
    )
    r = subprocess.run([sys.executable, "-c", code, str(spoke)], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True)
    assert r.returncode != 0 and "frontmatter" in r.stderr, r.stdout + r.stderr
    assert _git(spoke, *refs).stdout == before
