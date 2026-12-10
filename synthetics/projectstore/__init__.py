"""Storage backends for project memory (storage P1, P0 r0 3.1).

``projects.ProjectStore`` keeps every rule (validation, fold, grants, asks, redaction, export); a backend only
stores rows. Single box uses ``SqliteProjectBackend``: one SQLite file per project, exactly as before this split.
"""

from .base import ProjectBackend
from .sqlite import SCHEMA, SqliteProjectBackend

__all__ = ["ProjectBackend", "SqliteProjectBackend", "SCHEMA"]
