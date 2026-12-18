"""Assemble ready evidence packets while retaining held checks in the manifest."""
from copy import deepcopy
import hashlib
import json
import re


FAMILY = "evidence_packet_assembly"
PACKETS = frozenset({"alpha", "beta", "gamma"})
OUTPUTS = ("manifest.json", *(f"packets/{name}.json" for name in sorted(PACKETS)))
FILE_KEYS = frozenset({"policy", "requests", "evidence"})


class EvidencePacketError(ValueError):
    pass


def policy_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compile_packet_flow(spec):
    if (not isinstance(spec, dict) or spec.keys() != {"kind", "version", "policy_sha256", "files"}
            or spec["kind"] != FAMILY or type(spec["version"]) is not int or spec["version"] != 1
            or not isinstance(spec["policy_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", spec["policy_sha256"])):
        raise EvidencePacketError("invalid evidence packet workflow")
    files = spec["files"]
    if (not isinstance(files, dict) or files.keys() != FILE_KEYS
            or not all(isinstance(path, str) and re.fullmatch(r"[A-Za-z0-9_-]+\.(?:json|txt)", path)
                       and path not in OUTPUTS for path in files.values())
            or len(set(files.values())) != len(files)):
        raise EvidencePacketError("invalid evidence packet file bindings")
    return deepcopy(spec)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise EvidencePacketError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def source_path(value):
    if not isinstance(value, str) or not value.startswith("sources/") or any(c in value for c in "\\:\x00"):
        return False
    return all(part and part not in {".", ".."} for part in value.split("/"))


def read_inputs(spec, inputs):
    files = spec["files"]
    policy = inputs.get(files["policy"])
    if not isinstance(policy, str) or policy_digest(policy) != spec["policy_sha256"]:
        raise EvidencePacketError("evidence policy changed or is unavailable")
    try:
        requests, evidence = (json.loads(inputs[files[key]], object_pairs_hook=unique_keys)
                              for key in ("requests", "evidence"))
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise EvidencePacketError("invalid evidence packet inputs") from error
    if (not isinstance(requests, dict) or requests.keys() - PACKETS
            or any(not isinstance(checks, list) or not all(isinstance(check, str) and check.strip()
                                                           for check in checks) for checks in requests.values())
            or not isinstance(evidence, list)):
        raise EvidencePacketError("invalid packet names or requirements")
    latest = {}
    for row in evidence:
        if (not isinstance(row, dict) or row.keys() != {"check", "revision", "source", "approved", "result"}
                or not isinstance(row["check"], str) or not row["check"].strip()
                or type(row["revision"]) is not int or row["revision"] < 0
                or not source_path(row["source"]) or type(row["approved"]) is not bool
                or row["result"] not in ("pass", "fail")):
            raise EvidencePacketError("invalid evidence record")
        check, revision = row["check"], row["revision"]
        if check not in latest or revision > latest[check][0]:
            latest[check] = (revision, set())
        if revision == latest[check][0]:
            latest[check][1].add((row["source"], row["result"], row["approved"]))
    return requests, latest


def check_evidence(records, inputs):
    if not records:
        return {"reason": "missing_evidence", "source": None}
    if len(records) != 1:
        return {"reason": "conflicting_evidence", "source": None}
    source, result, approved = next(iter(records))
    content = inputs.get(source)
    if not approved:
        reason = "unapproved_evidence"
    elif not isinstance(content, str) or not content.strip():
        reason = "missing_source"
    elif result == "fail":
        reason = "failed_check"
    else:
        return {"reason": "ready", "source": source}
    return {"reason": reason, "source": None}


def packet_outputs(manifest, inputs, output_paths):
    if not isinstance(manifest, dict) or manifest.keys() - PACKETS:
        raise EvidencePacketError("invalid evidence packet manifest")
    drafts = {}
    blocked_reasons = {"missing_evidence", "conflicting_evidence", "unapproved_evidence",
                       "missing_source", "failed_check"}
    for packet, item in manifest.items():
        if (not isinstance(item, dict) or item.keys() != {"status", "checks"}
                or not isinstance(item["checks"], dict)):
            raise EvidencePacketError("invalid packet manifest entry")
        required = item["checks"]
        ready = True
        for row in required.values():
            if not isinstance(row, dict) or row.keys() != {"reason", "source"}:
                raise EvidencePacketError("invalid evidence check decision")
            if row["reason"] == "ready":
                if (not source_path(row["source"]) or not isinstance(inputs.get(row["source"]), str)
                        or not inputs[row["source"]].strip()):
                    raise EvidencePacketError("ready check uses an unavailable source")
            elif isinstance(row["reason"], str) and row["reason"] in blocked_reasons and row["source"] is None:
                ready = False
            else:
                raise EvidencePacketError("invalid held evidence check")
        if item["status"] != ("ready" if ready else "held"):
            raise EvidencePacketError("packet status disagrees with its checks")
        if ready:
            drafts[f"packets/{packet}.json"] = {"entries": [
                {"check": check, "source": row["source"], "text": inputs[row["source"]]}
                for check, row in sorted(required.items())
            ]}
    outputs = {"manifest.json": {"packets": manifest}, **drafts}
    if outputs.keys() - set(output_paths):
        raise EvidencePacketError("evidence packet output exceeds the file contract")
    return {"status": "completed",
            "writes": {path: json.dumps(value, ensure_ascii=False) for path, value in outputs.items()}}


def execute_packet_flow(spec, inputs, output_paths):
    requests, latest = read_inputs(spec, inputs)
    manifest = {}
    checks = {check: check_evidence(latest.get(check, (None, ()))[1], inputs)
              for check in {check for ids in requests.values() for check in ids}}
    for packet, requested in sorted(requests.items()):
        required = {check: checks[check] for check in sorted(set(requested))}
        ready = all(row["reason"] == "ready" for row in required.values())
        manifest[packet] = {"status": "ready" if ready else "held", "checks": required}
    trace = [{"packet": name, **item} for name, item in manifest.items()]
    return packet_outputs(manifest, inputs, output_paths), trace
