
"""Select a compatible frozen executable and confine its proposed writes."""
import hashlib
import json
import re

from .workflow_schema import validate_workflow


ROUTE_PATH = "route.json"
REVIEW_REASONS = {"no_match", "ambiguous_intent"}


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate routing key: {key}")
        result[key] = value
    return result


def _object(text):
    value = json.loads(text, object_pairs_hook=_unique_keys)
    if not isinstance(value, dict):
        raise ValueError("expected routing object")
    return value


def workflow_sha256(workflow):
    payload = json.dumps(workflow, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _names(value):
    return (isinstance(value, list) and bool(value)
            and all(isinstance(item, str) and bool(item.strip()) for item in value)
            and len(set(value)) == len(value))


def _with_review(reason, detail=None):
    trace = {"step": "route", "decision": "review", "reason": reason}
    if detail:
        trace["detail"] = detail
    return {"decision": "review", "reason": reason, "workflow": None}, trace


def read_context(inputs, registry):
    request = inputs["request.txt"]
    catalog = _object(inputs["workflow_catalog.json"])
    revisions = _object(inputs["environment.json"])["policy_revisions"]
    terms = registry["intent_terms"]
    if (type(registry.get("version")) is not int or registry["version"] != 1
            or not isinstance(registry["workflows"], dict) or not isinstance(terms, dict)
            or not isinstance(request, str) or not request.strip()
            or not isinstance(revisions, dict)
            or any(not _names(values) for values in terms.values())):
        raise ValueError("invalid routing context or registry")
    for entry in catalog.values():
        if (not isinstance(entry, dict)
                or any(not isinstance(entry.get(key), str) or not entry[key].strip()
                       for key in ("type", "intent", "policy_key", "policy_revision"))
                or not all(_names(entry.get(key)) for key in ("required_files", "outputs"))):
            raise ValueError("invalid installed workflow descriptor")
    return request, catalog, revisions, terms


def has_intent_evidence(evidence, terms):
    return any(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", evidence, re.IGNORECASE)
               for term in terms)


def _proposal_is_grounded(reply, request, descriptions):
    if not isinstance(reply, dict) or reply.keys() != {"intent", "evidence"}:
        return False
    kind, evidence = reply["intent"], reply["evidence"]
    return (isinstance(kind, str) and kind in descriptions and isinstance(evidence, str)
            and bool(evidence.strip()) and evidence in request)


def _review_reason(reply):
    if isinstance(reply, dict) and reply.keys() == {"intent", "reason"} and reply["intent"] == "review":
        reason = reply["reason"]
        if isinstance(reason, str) and reason in REVIEW_REASONS:
            return reason
    return None


def _has_context_outside_quotes(request, evidence):
    delimiters = (r'"[^"\r\n]*"', '\u201c[^\u201d]*\u201d', '\u300c[^\u300d]*\u300d',
                  '\u300e[^\u300f]*\u300f', r'\x60[^\x60\r\n]*\x60')
    quoted = [match.span() for match in re.finditer("|".join(delimiters), request)]
    return any(not any(start <= match.start() and match.end() <= end for start, end in quoted)
               for match in re.finditer(re.escape(evidence), request))


def contract_scope(workflow):
    spec = workflow.get("executable") or {}
    if workflow.get("family") == "shift_scheduling" and spec.get("kind") == "shift_schedule":
        return "staffing", {"roster.json", "policy.txt"}, {"schedule.json"}
    if workflow.get("family") == "asset_loans" and spec.get("kind") == "asset_loans":
        bindings = spec["files"]
        return ("equipment", {bindings[key] for key in ("assets", "requests", "state", "policy", "handbook")},
                {bindings[key] for key in ("state", "report", "outbox")})
    raise ValueError("registry workflow has no routing executor")


def plan_route(inputs, output_paths, registry, classify, *, verify=None, reconsider=None):
    """The classifier sees only request text and intent descriptions."""
    try:
        request, catalog, revisions, terms = read_context(inputs, registry)
    except (ValueError, KeyError, TypeError):
        return (*_with_review("invalid_routing_context"), None)

    descriptions = {}
    for entry in catalog.values():
        descriptions.setdefault(entry["type"], entry["intent"])
    reply = classify(request, descriptions)
    if not isinstance(reply, dict):
        return (*_with_review("intent_unavailable"), None)
    reconsidered = False
    if reply.get("intent") == "review":
        reason = _review_reason(reply)
        if reason != "ambiguous_intent" or reconsider is None:
            return (*_with_review(reason or "intent_unavailable"), None)
        reply = reconsider(request, descriptions)
        if reason := _review_reason(reply):
            return (*_with_review(reason, "independent hold review"), None)
        if (not _proposal_is_grounded(reply, request, descriptions) or
                not _has_context_outside_quotes(request, reply["evidence"])):
            return (*_with_review("ambiguous_intent", "hold review gave no grounded authorization"), None)
        reconsidered = True

    kind = reply.get("intent")
    evidence = reply.get("evidence")
    grounded = _proposal_is_grounded(reply, request, descriptions)
    if grounded and verify is None and not reconsidered:
        grounded = has_intent_evidence(evidence, terms.get(kind, ()))
    if not grounded:
        reason = ("ambiguous_intent" if len(descriptions) > 1 and not
                  any(has_intent_evidence(request, terms.get(key, ())) for key in descriptions)
                  else "intent_unverified")
        return (*_with_review(reason), None)
    if verify is not None and not reconsidered and not _has_context_outside_quotes(request, evidence):
        return (*_with_review("intent_unverified", "quoted evidence alone"), None)

    compatible = [(name, entry) for name, entry in catalog.items()
                  if entry["type"] == kind and revisions.get(entry["policy_key"]) == entry["policy_revision"]]
    if not compatible:
        return (*_with_review("policy_changed"), None)
    if len(compatible) > 1:
        return (*_with_review("ambiguous_workflow"), None)
    name, entry = compatible[0]
    if set(entry["required_files"]) - inputs.keys():
        return (*_with_review("missing_inputs"), None)
    try:
        record = registry["workflows"][name]
        raw = record["workflow"]
        checksum = workflow_sha256(raw)
        if (checksum != record["sha256"]
                or any(record[key] != entry[key] for key in ("type", "policy_key", "policy_revision"))):
            raise ValueError("workflow identity or revision mismatch")
        workflow = validate_workflow(raw)
        runtime_kind, required, outputs = contract_scope(workflow)
        if (runtime_kind != kind or required != set(entry["required_files"])
                or outputs != set(entry["outputs"]) or ROUTE_PATH in outputs
                or not outputs <= set(output_paths)):
            raise ValueError("workflow read/write contract mismatch")
    except (ValueError, KeyError, TypeError):
        return (*_with_review("invalid_workflow_binding"), None)

    if verify is not None and not reconsidered:
        confirmation = verify(request, descriptions)
        if reason := _review_reason(confirmation):
            return (*_with_review(reason, "independent intent review"), None)
        if (not _proposal_is_grounded(confirmation, request, descriptions)
                or not _has_context_outside_quotes(request, confirmation["evidence"])):
            return (*_with_review("intent_verification_failed", "no grounded confirmation"), None)
        if confirmation["intent"] != kind:
            return (*_with_review("ambiguous_intent", "independent intent disagrees"), None)

    route = {"decision": "reuse", "reason": "matched", "workflow": name}
    trace = {"step": "route", **route, "policy_revision": entry["policy_revision"],
             "workflow_sha256": checksum, "evidence": evidence,
             "input_paths": sorted(required), "output_paths": sorted(outputs)}
    if reconsidered:
        trace["hold_reconsideration"] = "authorized"
    elif verify is not None:
        trace["intent_verification"] = "agreed"
    return route, trace, workflow
