"""Deterministic endpoint process detection rule tests."""
from app.endpoint.detection_rules import evaluate_process_event


def test_detects_known_credential_access_tool_by_windows_basename():
    findings = evaluate_process_event({
        "processes": [
            {"pid": 4242, "name": r"C:\Tools\Mimikatz.exe"},
            {"pid": 12, "name": "explorer.exe"},
        ]
    })
    assert len(findings) == 1
    assert findings[0]["rule_id"] == "endpoint.credential_access_tool_observed"
    assert findings[0]["severity"] == "medium"
    assert findings[0]["evidence"]["matched_processes"] == [
        {"name": "mimikatz", "pids": [4242]}
    ]
    assert findings[0]["evidence"]["command_line_collected"] is False


def test_detects_linux_and_macos_tool_names_and_deduplicates_pids():
    findings = evaluate_process_event({
        "processes": [
            {"pid": 100, "name": "/usr/local/bin/pypykatz"},
            {"pid": 100, "name": "pypykatz"},
            {"pid": 200, "name": "/opt/tools/rubeus"},
        ]
    })
    assert len(findings) == 1
    assert findings[0]["evidence"]["matched_processes"] == [
        {"name": "pypykatz", "pids": [100]},
        {"name": "rubeus", "pids": [200]},
    ]


def test_does_not_match_substrings_or_common_processes():
    assert evaluate_process_event({
        "processes": [
            {"pid": 1, "name": "mimikatz-helper"},
            {"pid": 2, "name": "python"},
            {"pid": 3, "name": "procdump"},
        ]
    }) == []


def test_ignores_malformed_or_non_object_process_inventory():
    assert evaluate_process_event(None) == []
    assert evaluate_process_event({"processes": "mimikatz"}) == []
    assert evaluate_process_event({"processes": [
        None, {"name": "mimikatz", "pid": True},
        {"name": "mimikatz", "pid": -1},
    ]})[0]["evidence"]["matched_processes"] == [
        {"name": "mimikatz", "pids": []}
    ]


def test_bounds_process_scan_and_evidence_pids():
    payload = {"processes": [{"pid": n, "name": "mimikatz"} for n in range(2050)]}
    findings = evaluate_process_event(payload)
    assert len(findings) == 1
    assert len(findings[0]["evidence"]["matched_processes"][0]["pids"]) == 32
