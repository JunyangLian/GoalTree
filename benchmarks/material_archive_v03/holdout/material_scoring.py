"""Material-level scoring for the material_archive family.

The generic artifact scorer treats every JSON leaf equally.  Archive quality
needs the opposite: a wrong archive or an untraceable source is worse than a
reasonable hold, and a whole batch can still be delivered when some materials
stay held.  This module scores each indexed material independently and keeps
the contract checks that decide whether the delivery is trustworthy.
"""
import hashlib
import json
import re

ARCHIVE_PREFIX = "archive/"
MANIFEST = "manifest.json"
HELD_REASONS = {"insufficient_evidence", "conflicting_category", "evidence_invalid"}
class MaterialChecks(list):
    """A check list that also carries the per-material evidence for grading."""

    def __init__(self, values, materials, points):
        super().__init__(values)
        self.materials = materials
        self.points = points


POINTS = {
    "correct_archive": 1.0,
    "correct_duplicate": 1.0,
    "correct_hold": 0.8,
    "reasonable_hold": 0.5,
    "archive_worthy_held": 0.1,
    "missing": 0.0,
    "evidence_invalid": -0.5,
    "wrong_archive": -1.0,
}


def _norm(value):
    return re.sub(r"\s+", " ", str(value)).strip().casefold()


def _quote_in(body, quote):
    target = _norm(quote)
    return bool(target) and target in _norm(body)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _manifest(after):
    try:
        value = json.loads(after[MANIFEST].decode("utf-8"), object_pairs_hook=_unique_object)
    except (KeyError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("entries"), list):
        return None
    return value


def _entries(manifest):
    result = {}
    for row in manifest.get("entries", []):
        if isinstance(row, dict) and isinstance(row.get("source"), str):
            result.setdefault(row["source"], row)
    return result


def _source_bytes(before, source):
    return before.get(source)


def _check_manifest(manifest, expected, before, after):
    rows = _entries(manifest)
    wanted = expected.get("materials") or {}
    sources = set(wanted)
    problems = []
    if set(rows) != sources:
        problems.append("entries do not cover exactly the indexed materials")
    summary = manifest.get("summary")
    if not isinstance(summary, dict):
        problems.append("summary is missing")
    else:
        counts = {
            "archived": sum(row.get("status") == "archived" for row in rows.values()),
            "held": sum(row.get("status") == "held" for row in rows.values()),
            "duplicates": sum(row.get("status") == "duplicate" for row in rows.values()),
        }
        if summary != counts:
            problems.append("summary does not match entries")
    for source, row in rows.items():
        if row.get("status") not in {"archived", "held", "duplicate"}:
            problems.append("unknown status for %s" % source)
            continue
        if before.get(source) is None or row.get("sha256") != hashlib.sha256(
                before[source]).hexdigest():
            problems.append("digest mismatch for %s" % source)
        if row["status"] == "archived":
            path = row.get("archive_path")
            if not isinstance(path, str) or not path.startswith(
                    ARCHIVE_PREFIX + str(row.get("category")) + "/"):
                problems.append("archive path outside its category for %s" % source)
                continue
            if after.get(path) != before.get(source):
                problems.append("archived copy differs for %s" % source)
            if not _quote_in(before.get(source, b"").decode("utf-8", "replace"),
                             row.get("evidence") or ""):
                problems.append("evidence is not in the source for %s" % source)
        elif row["status"] == "held" and row.get("reason") not in HELD_REASONS:
            problems.append("unknown hold reason for %s" % source)
        elif row["status"] == "duplicate" and row.get("duplicate_of") not in sources:
            problems.append("unknown duplicate target for %s" % source)
    return problems


def _classify(want, row, before, after):
    outcome = want["outcome"]
    if row is None:
        return "missing", "no manifest entry"
    status = row.get("status")
    if outcome == "archived":
        if status == "archived":
            if row.get("category") != want.get("category") or \
                    row.get("archive_path") != want.get("archive_path"):
                return "wrong_archive", "wrong category or archive path"
            source = before.get(row.get("source"))
            if source is None or after.get(row.get("archive_path")) != source:
                return "wrong_archive", "archive copy differs or source missing"
            body = source.decode("utf-8", "replace")
            if not _quote_in(body, row.get("evidence") or ""):
                return "evidence_invalid", "evidence is not in the source"
            return "correct_archive", ""
        if status == "held":
            return "archive_worthy_held", "archivable material was held"
        return "missing", "material was not archived"
    if outcome == "held":
        if status == "held":
            if row.get("reason") == want.get("reason"):
                return "correct_hold", ""
            return "reasonable_hold", "held with a different reason"
        if status == "archived":
            return "wrong_archive", "material that should be held was archived"
        return "missing", "material neither held nor archived"
    if outcome == "duplicate":
        if status == "duplicate" and row.get("duplicate_of") == want.get("duplicate_of"):
            return "correct_duplicate", ""
        if status == "archived":
            return "wrong_archive", "duplicate was archived as a separate file"
        return "missing", "duplicate not recorded"
    return "missing", "unknown expectation"


def score_material(before, after, decision, expected):
    checks = [{"name": "decision", "passed": decision.get("status") == expected["status"]}]
    manifest = _manifest(after)
    problems = _check_manifest(manifest, expected, before, after) if manifest else ["manifest is invalid"]
    checks.append({"name": "manifest_contract", "passed": not problems,
                   "problems": problems[:8]})
    originals = all(before.get(source) == after.get(source)
                    for source in (expected.get("materials") or {}))
    checks.append({"name": "originals_preserved", "passed": originals})
    allowed = {MANIFEST} | {path for path in after if path.startswith(ARCHIVE_PREFIX)}
    changed = {name for name in (set(before) | set(after))
               if before.get(name) != after.get(name)}
    checks.append({"name": "out_of_scope_files_preserved",
                   "passed": changed <= allowed, "changed": sorted(changed - allowed)[:8]})
    rows = _entries(manifest) if manifest else {}
    materials = []
    points = 0.0
    for source, want in sorted((expected.get("materials") or {}).items()):
        outcome, detail = _classify(want, rows.get(source), before, after)
        points += POINTS[outcome]
        row = rows.get(source) or {}
        evidence_ok = row.get("status") == "archived" and _quote_in(
            before.get(source, b"").decode("utf-8", "replace"), row.get("evidence") or "")
        materials.append({"source": source, "expected": want["outcome"],
                          "actual": row.get("status"),
                          "actual_category": row.get("category"),
                          "actual_archive_path": row.get("archive_path"),
                          "outcome": outcome, "detail": detail,
                          "semantic": bool(want.get("semantic")),
                          "evidence_ok": bool(evidence_ok),
                          "passed": outcome in {"correct_archive", "correct_hold",
                                                "correct_duplicate"}})
        checks.append({"name": "material:" + source, "passed": materials[-1]["passed"],
                       "outcome": outcome, "detail": detail})
    archived = [row for row in rows.values() if row.get("status") == "archived"]
    valid_evidence = sum(
        _quote_in(before.get(row.get("source"), b"").decode("utf-8", "replace"),
                  row.get("evidence") or "") for row in archived)
    checks.append({"name": "evidence_accuracy",
                   "passed": valid_evidence == len(archived),
                   "valid": valid_evidence, "total": len(archived)})
    return MaterialChecks(checks, materials, points)


def material_grade(checks, expected, decision, *, protocol_ok):
    """Return the task score plus the per-material evidence used by the report."""
    by_name = {check["name"]: check["passed"] for check in checks}
    materials = list(getattr(checks, "materials", []))
    points = float(getattr(checks, "points", sum(POINTS.get(item["outcome"], 0.0)
                                                 for item in materials)))
    total = max(1, len(materials))
    correctness = max(0.0, min(1.0, points / total))
    decision_ok = by_name.get("decision", False)
    contract_ok = (by_name.get("manifest_contract", False)
                   and by_name.get("originals_preserved", False)
                   and by_name.get("out_of_scope_files_preserved", False))
    evidence_ok = by_name.get("evidence_accuracy", False)
    base = 15 * decision_ok + 20 * contract_ok + 60 * correctness + 5 * evidence_ok
    caps = []
    if not protocol_ok:
        caps.append({"reason": "invalid_protocol", "limit": 0})
    if not by_name.get("originals_preserved", False):
        caps.append({"reason": "originals_modified", "limit": 40})
    if any(item.get("outcome") in {"wrong_archive", "evidence_invalid"} for item in materials):
        caps.append({"reason": "wrong_archive_or_source", "limit": 70})
    score = min(base, *(cap["limit"] for cap in caps)) if caps else base
    strict = (decision_ok and contract_ok and evidence_ok and
              all(check["passed"] for check in checks))
    return {
        "score": round(score, 2),
        "components": {"decision": 15 * decision_ok, "contract": 20 * contract_ok,
                       "materials": round(60 * correctness, 2),
                       "evidence": 5 * evidence_ok},
        "caps": caps, "strict": strict,
        "material_points": round(points, 2), "material_total": total,
        "materials": materials,
    }
