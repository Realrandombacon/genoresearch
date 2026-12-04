"""
File reading tool — lets the agent read any project file (sequences, findings, logs).
"""

import os
import logging

from config import BASE_DIR, RUN_DIR, SEQUENCES_DIR, ALIGNMENTS_DIR, FINDINGS_DIR, DATA_DIR

log = logging.getLogger("genoresearch.file_tools")

# Allowed root directories (security: don't let the agent read outside the project)
# SEQUENCES_DIR / ALIGNMENTS_DIR are listed explicitly because runs may share
# them through a Windows junction that resolves outside RUN_DIR.
ALLOWED_ROOTS = [BASE_DIR, RUN_DIR, SEQUENCES_DIR, ALIGNMENTS_DIR]

# Files the agent must never read, even inside the project: secrets would end up
# in the LLM context and could leak into findings (which are published).
_BLOCKED_NAMES = {".env", ".netrc", ".pypirc", "id_rsa", "id_ed25519"}
_BLOCKED_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx")
_BLOCKED_DIR_PARTS = {".git", ".ssh", ".claude", ".venv", "venv", "__pycache__"}


def _is_within(path: str, root: str) -> bool:
    """True if `path` is `root` or inside it (no prefix tricks like root + '-evil')."""
    try:
        return os.path.commonpath([path, os.path.realpath(root)]) == os.path.realpath(root)
    except ValueError:  # different drives on Windows
        return False


def _is_blocked(path: str) -> bool:
    """True for secret files and VCS/tooling internals the agent has no reason to read."""
    name = os.path.basename(path).lower()
    if name in _BLOCKED_NAMES or name.startswith(".env") or name.endswith(_BLOCKED_SUFFIXES):
        return True
    parts = {p.lower() for p in path.replace("\\", "/").split("/")}
    return bool(parts & _BLOCKED_DIR_PARTS)


def _is_allowed(path: str) -> bool:
    return any(_is_within(path, root) for root in ALLOWED_ROOTS) and not _is_blocked(path)


def read_file(*args, **kwargs) -> str:
    """
    Read the contents of a file. Searches in sequences/, findings/, and project root.

    Args:
        filepath: Filename or relative path (e.g. 'NM_000041.4.fasta', 'findings/BRCA1.md')
    """
    filepath = ""
    if args:
        filepath = str(args[0])
    if not filepath:
        for key in ("filepath", "path", "file", "filename", "name"):
            if key in kwargs:
                filepath = str(kwargs[key])
                break
    if not filepath:
        return "[ERROR] No filepath specified. Usage: read_file('filename.fasta')"

    # Search order: exact path, sequences dir, findings dir, data dir, project root
    candidates = [
        filepath,
        os.path.join(SEQUENCES_DIR, filepath),
        os.path.join(FINDINGS_DIR, filepath),
        os.path.join(DATA_DIR, filepath),
        os.path.join(BASE_DIR, filepath),
    ]

    resolved = None
    for candidate in candidates:
        # realpath resolves symlinks/junctions and '..' before the containment check
        full = os.path.realpath(candidate)
        if _is_allowed(full) and os.path.isfile(full):
            resolved = full
            break

    if not resolved:
        return f"[ERROR] File not found: '{filepath}'. Try list_sequences() to see available files."

    try:
        size = os.path.getsize(resolved)
        if size > 500_000:
            # For large files, read first + last portion
            with open(resolved, "r", encoding="utf-8", errors="replace") as f:
                head = f.read(5000)
            return (
                f"[File: {os.path.basename(resolved)} — {size:,} bytes, showing first 5KB]\n\n"
                f"{head}\n\n[... truncated — file too large to display in full ...]"
            )

        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()

        return f"[File: {os.path.basename(resolved)} — {size:,} bytes]\n\n{content}"

    except (FileNotFoundError, OSError, ValueError) as e:
        log.error("Failed to read file '%s': %s", resolved, e)
        return f"[ERROR] Could not read file: {e}"
