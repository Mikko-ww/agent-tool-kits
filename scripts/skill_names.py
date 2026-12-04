"""Naming policy for standalone and bundled vault skills."""

import re

_VAULT_SKILL_NAME = re.compile(r"mk-[a-z0-9]+(?:-[a-z0-9]+)*")


def is_vault_skill_name(name: str) -> bool:
    return len(name) <= 64 and _VAULT_SKILL_NAME.fullmatch(name) is not None
