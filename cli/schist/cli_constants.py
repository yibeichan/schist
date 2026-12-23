# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Values the argument parser shares with the command modules.

Kept free of imports, so building the parser loads no command module.
"""

GRADES: tuple[str, ...] = ("taught", "good", "partial", "missed", "busy", "known")
STATES: tuple[str, ...] = ("new", "learning", "known", "retired")

# Default of the deprecated --scope-prefix flag, so `init` can tell a
# user-supplied custom value apart and warn.
SCOPE_PREFIX_LEGACY_DEFAULT = "research"
