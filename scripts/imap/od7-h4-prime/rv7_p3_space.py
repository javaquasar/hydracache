"""Capacity projection for retaining every position of the V4.1 series."""

import os
from pathlib import Path
from shutil import disk_usage
from stat import S_ISDIR

from local188.i5_common import RESERVE

MIB = 1 << 20
# V3 work includes the raw data, run journals and the first public copy.
# RV8 V3 archive: 110k GET scout projects 338,207,812 B incl. the full
# claim-to-last-sample unexplained gap. Work holds two copies plus logs.
# Keep >2x in aggregate and reserve one journal per role in addition.
WORK_BYTES_PER_POSITION = 512 * MIB
EXPORT_BYTES_PER_POSITION = 192 * MIB  # Second public copy.
JOURNAL_BYTES_PER_POSITION_PER_ROOT = MIB


def _directory_device(path: Path, role: str) -> int:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError) as error:
        raise ValueError(f"{role} must be an existing directory") from error
    if not S_ISDIR(info.st_mode):
        raise ValueError(f"{role} must be an existing directory")
    return info.st_dev


def _available_bytes(path: Path) -> int:
    if hasattr(os, "statvfs"):
        info = os.statvfs(path)
        return info.f_bavail * info.f_frsize
    return disk_usage(path).free


def estimate(work: Path, export: Path, remaining: int) -> dict:
    """Project bytes for all remaining positions while retaining earlier artifacts.

    Allow space for the series journal under work and its hash records under export.
    Each root gets its own journal allowance, even when both share one device.
    """
    if type(remaining) is not int or not 1 <= remaining <= 20:
        raise ValueError("remaining must be an integer from 1 to 20")

    budgets = {}
    for role, path, per_position in (
        ("work", work, WORK_BYTES_PER_POSITION),
        ("export", export, EXPORT_BYTES_PER_POSITION),
    ):
        device = _directory_device(path, role)
        free = _available_bytes(path)
        volume = budgets.setdefault(device, dict(device=device, roles=[], reserve_bytes=RESERVE,
                                                 required_bytes=RESERVE, free_bytes=free))
        volume["roles"].append(role)
        volume["required_bytes"] += (per_position + JOURNAL_BYTES_PER_POSITION_PER_ROOT) * remaining
        volume["free_bytes"] = min(volume["free_bytes"], free)

    volumes = list(budgets.values())
    for volume in volumes:
        volume["shortfall_bytes"] = max(0, volume["required_bytes"] - volume["free_bytes"])
    return dict(remaining=remaining, sufficient=not any(v["shortfall_bytes"] for v in volumes),
                volumes=volumes, work_bytes_per_position=WORK_BYTES_PER_POSITION,
                export_bytes_per_position=EXPORT_BYTES_PER_POSITION,
                journal_bytes_per_position_per_root=JOURNAL_BYTES_PER_POSITION_PER_ROOT)


def check_journal_room(work, export):
    """Keep enough for remaining metadata on each root as well as the reserve."""
    roots = {}
    for path in (work, export):
        device = path.stat().st_dev
        roots[device] = roots.get(device, RESERVE) + JOURNAL_BYTES_PER_POSITION_PER_ROOT
    for path in (work, export):
        if _available_bytes(path) < roots[path.stat().st_dev]:
            raise ValueError("insufficient space for journal and reserve")


def require_space(work: Path, export: Path, remaining: int) -> dict:
    """Require every device to cover its full budget and return the projection."""
    report = estimate(work, export, remaining)
    if not report["sufficient"]:
        shortages = [
            f"{'/'.join(volume['roles'])} device {volume['device']} requires "
            f"{volume['required_bytes']} bytes, has {volume['free_bytes']} bytes available "
            f"(shortfall {volume['shortfall_bytes']} bytes)"
            for volume in report["volumes"] if volume["shortfall_bytes"]
        ]
        raise ValueError("insufficient space: " + "; ".join(shortages))
    return report
