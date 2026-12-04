"""Identifier patterns shared by the Store and the adapters (#188, #187 review nit d2).

Kept in a module of its own so an adapter that must never load the Store (telegram_homes, Codex F2a) can use the
same pattern as the Store. Match with ``fullmatch``.
"""
import re

EMPLOYEE_ID = re.compile(r"employee-[0-9a-f]{32}")  # a canonical employee ID, never an alias
