# SPDX-FileCopyrightText: 2026 Yibei Chen
#
# SPDX-License-Identifier: Apache-2.0

"""Spoke configuration persistence (.schist/spoke.yaml)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

SPOKE_CONFIG_FILE = ".schist/spoke.yaml"


class SpokeConfigError(ValueError):
    """spoke.yaml cannot be read, parsed, or lacks a required key.

    The message is one line and names the file.
    """


@dataclass
class SpokeConfig:
    hub: str
    identity: str
    scope: str
    scope_convention: str = "flat"


def spoke_config_path(vault_path: str) -> Path:
    return Path(vault_path) / SPOKE_CONFIG_FILE


def is_spoke(vault_path: str) -> bool:
    return spoke_config_path(vault_path).is_file()


def load_spoke_config(vault_path: str) -> SpokeConfig:
    """Load spoke.yaml, raising SpokeConfigError if it is unusable.

    Value types are not checked here: the write check in writable.py needs only
    `identity` and skips a config that fails to load.
    """
    path = spoke_config_path(vault_path)
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except UnicodeDecodeError as e:
        raise SpokeConfigError(f"cannot read {path}: not UTF-8 text ({e})") from e
    except (OSError, ValueError, KeyError, yaml.YAMLError) as e:
        # ValueError and KeyError come from PyYAML's value constructors (an
        # impossible date, `!!bool maybe`).
        reason = " ".join(str(e).split())
        raise SpokeConfigError(f"cannot read {path}: {reason}") from e
    if not isinstance(data, dict):
        raise SpokeConfigError(f"{path}: expected a mapping with hub, identity, and scope")
    for key in ("hub", "identity", "scope"):
        if key not in data:
            raise SpokeConfigError(f"{path}: missing required key '{key}'")
    return SpokeConfig(
        hub=data["hub"],
        identity=data["identity"],
        scope=data["scope"],
        scope_convention=data.get("scope_convention", "flat"),
    )


def save_spoke_config(vault_path: str, config: SpokeConfig) -> None:
    path = spoke_config_path(vault_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "hub": config.hub,
        "identity": config.identity,
        "scope": config.scope,
        "scope_convention": config.scope_convention,
    }
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False)
