"""Explicit shared authentication ownership without credential copies/hardlinks."""

import os
from pathlib import Path

#: Production keeps authentication state on E: (the data drive with free space);
#: C: is always rejected.  CI runners only have an ephemeral D: workspace, so
#: they may add that drive explicitly instead of weakening the default.
_DEFAULT_ALLOWED_DRIVES = {"E:"}


def _allowed_drives() -> set[str]:
    drives = set(_DEFAULT_ALLOWED_DRIVES)
    raw = os.environ.get("CNNC_AUTH_ALLOWED_DRIVES", "")
    for item in raw.split(","):
        value = item.strip().upper()
        if value:
            drives.add(value)
    return drives


def get_auth_data_dir(repo_root: Path) -> Path:
    override = os.environ.get("CNNC_AUTH_DATA_DIR", "").strip()
    path = Path(override) if override else Path(repo_root) / "data"
    if not path.is_absolute():
        raise ValueError("CNNC_AUTH_DATA_DIR must be absolute")
    path = path.resolve()
    if os.name == "nt" and path.drive.upper() not in _allowed_drives():
        raise ValueError(
            "CNNC authentication data must remain on E drive "
            "(set CNNC_AUTH_ALLOWED_DRIVES to add a CI-only drive)"
        )
    return path
