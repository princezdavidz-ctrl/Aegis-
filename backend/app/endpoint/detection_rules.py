"""Deterministic endpoint process detection rules.

The collector intentionally omits command lines and process memory. Rules use
only bounded executable names and PIDs, and findings describe indicators rather
than asserting compromise.
"""
from __future__ import annotations

from pathlib import PurePosixPath, PureWindowsPath
from typing import Any


_CREDENTIAL_ACCESS_TOOLS = frozenset({
    "mimikatz", "nanodump", "pypykatz", "lazagne", "rubeus",
    "gsecdump", "pwdump", "wce", "lsassy", "secretsdump",
    "impacket-secretsdump", "handlekatz",
})


def _process_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > 512 or any(ord(ch) < 32 for ch in candidate):
        return None
    # Accept a basename from all three endpoint platforms, without trusting
    # path contents as command-line or file evidence.
    basename = PureWindowsPath(candidate).name
    basename = PurePosixPath(basename).name
    normalized = basename.casefold()
    if normalized.endswith(".exe"):
        normalized = normalized[:-4]
    return normalized or None


def evaluate_process_event(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Return zero or one bounded finding for a process inventory event."""
    processes = payload.get("processes")
    if not isinstance(processes, list):
        return []
    matches: dict[str, set[int]] = {}
    for process in processes[:2048]:
        if not isinstance(process, dict):
            continue
        name = _process_name(process.get("name"))
        if name not in _CREDENTIAL_ACCESS_TOOLS:
            continue
        pid = process.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or not 0 <= pid <= 2**31 - 1:
            pid = None
        matches.setdefault(name, set())
        if pid is not None:
            matches[name].add(pid)
    if not matches:
        return []
    evidence = {
        "indicator_type": "process_name_match",
        "matched_processes": [
            {"name": name, "pids": sorted(pids)[:32]}
            for name, pids in sorted(matches.items())
        ],
        "command_line_collected": False,
    }
    return [{
        "rule_id": "endpoint.credential_access_tool_observed",
        "severity": "medium",
        "title": "Credential-access utility observed",
        "description": (
            "The process inventory contains a utility commonly associated with credential "
            "access or credential dumping. Tool presence alone does not establish malicious "
            "activity; verify authorization, host role, and surrounding telemetry."
        ),
        "evidence": evidence,
    }]
