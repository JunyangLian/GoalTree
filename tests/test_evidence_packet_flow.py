import json

import pytest

from kernel.evidence_packet_flow import (
    FAMILY, OUTPUTS, EvidencePacketError, compile_packet_flow, execute_packet_flow, policy_digest,
)


POLICY = "Verified evidence rules"
FILES = {"policy": "policy.txt", "requests": "requests.json", "evidence": "evidence.json"}


def evidence(check, revision, source, approved=True):
    return {"check": check, "revision": revision, "source": source, "approved": approved, "result": "pass"}


def run(requests, evidence_rows, sources, *, policy=POLICY, allowed=OUTPUTS):
    spec = compile_packet_flow({"kind": FAMILY, "version": 1, "policy_sha256": policy_digest(POLICY), "files": FILES})
    inputs = {"policy.txt": policy, "requests.json": json.dumps(requests),
              "evidence.json": json.dumps(evidence_rows), **sources}
    result, _ = execute_packet_flow(spec, inputs, allowed)
    return {path: json.loads(content) for path, content in result["writes"].items()}


def test_current_unapproved_evidence_holds_its_packet_and_keeps_verbatim_sibling():
    text = "\u5bc6\u5c01\u5b8c\u597d\r\n  second line  \r\n"
    good = evidence("B", 4, "sources/accepted.txt")
    output = run(
        {"alpha": ["A"], "beta": ["B"]},
        [evidence("A", 3, "sources/approved-old.txt"), evidence("A", 5, "sources/new.txt", False), good, good],
        {"sources/accepted.txt": text, "sources/approved-old.txt": "Old", "sources/new.txt": "Current"},
    )
    assert set(output) == {"manifest.json", "packets/beta.json"}
    assert output["manifest.json"]["packets"]["alpha"]["checks"]["A"] == {
        "reason": "unapproved_evidence", "source": None,
    }
    assert output["packets/beta.json"]["entries"][0]["text"] == text


def test_conflicting_revision_does_not_use_an_older_record():
    output = run(
        {"alpha": ["A"]},
        [evidence("A", 7, "sources/left.txt"), evidence("A", 7, "sources/right.txt"),
         evidence("A", 6, "sources/stale.txt")],
        {"sources/left.txt": "Present", "sources/stale.txt": "Old"},
    )
    assert set(output) == {"manifest.json"}
    assert output["manifest.json"]["packets"]["alpha"]["checks"]["A"]["reason"] == "conflicting_evidence"


def test_policy_drift_and_read_or_write_scope_fail_closed():
    rows = [evidence("A", 1, "sources/file.txt")]
    with pytest.raises(EvidencePacketError, match="policy changed"):
        run({"alpha": ["A"]}, rows, {}, policy="Different policy")
    with pytest.raises(EvidencePacketError, match="invalid evidence record"):
        run({"alpha": ["A"]}, [evidence("A", 1, "sources/../policy.txt")], {})
    with pytest.raises(EvidencePacketError, match="exceeds the file contract"):
        run({"alpha": ["A"]}, rows, {"sources/file.txt": "Evidence"}, allowed=["manifest.json"])
