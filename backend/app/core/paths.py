"""Filesystem path-containment helpers.

Several endpoints build filesystem paths from database-stored
filenames. A raw ``str(path).startswith(str(base))`` prefix check is
NOT a containment check: a sibling directory that shares the prefix
(``renders`` vs ``renders_evil``) passes it, and an unchecked join
lets ``../`` segments and absolute paths escape the base entirely.

These helpers resolve the candidate (following symlinks) and use
``Path.is_relative_to`` so only paths genuinely inside the base are
accepted.
"""

from pathlib import Path
from typing import Optional, Union

PathLike = Union[str, Path]


def is_within(path: PathLike, base: PathLike) -> bool:
    """True only if *path* resolves to a location inside *base*."""
    try:
        return Path(path).resolve().is_relative_to(Path(base).resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def contained_join(base: PathLike, *parts: str) -> Optional[Path]:
    """Join *parts* onto *base* and resolve the result.

    Returns the resolved path when it stays inside *base*, else None.
    Absolute parts and ``..`` segments that escape the base are
    rejected, as are symlinks pointing outside it.
    """
    try:
        base_resolved = Path(base).resolve()
        candidate = base_resolved.joinpath(*parts).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if candidate.is_relative_to(base_resolved):
        return candidate
    return None
