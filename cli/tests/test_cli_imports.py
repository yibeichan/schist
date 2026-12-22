# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Which modules a CLI invocation loads."""

import subprocess
import sys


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
