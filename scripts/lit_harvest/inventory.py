"""Trace known articles through the saved inventory without rerunning discovery."""
from collections import Counter, defaultdict
from pathlib import Path
import re

from .downloader import sha256_file
from .models import PaperRecord, normalize_doi, normalize_pmcid, normalize_pmid
from .query_plan import validate_plan
from .reading import _candidate_map, read_json
from .sources import detect_identifier


def _known_key(value):
    if isinstance(value, str):
        prefix, _, raw = value.strip().partition(":")
        prefix, raw = prefix.lower(), raw.strip()
        normalize = {"doi": normalize_doi, "pmid": normalize_pmid, "pmcid": normalize_pmcid}.get(prefix)
        if normalize and (ident := normalize(raw)) and ident.casefold() == raw.casefold():
            return prefix + ":" + ident.casefold()
        if prefix == "openalex" and re.fullmatch(r"W[1-9][0-9]*", raw, re.I):
            return "openalex:" + raw.casefold()
    raise ValueError("Known IDs must be explicit doi:, pmid:, pmcid: or openalex: identifiers")


def recovery_plans(known, limits):
    """Separate, bounded identifier lookups. Never modify the original topic query."""
    lookups = []
    for item in known["items"]:
        if item["status"] != "not_observed":
            continue
        key = item["identifier"]
        kind, value = detect_identifier(key)
        if kind not in {"pmid", "doi", "pmcid"} or f"{kind}:{value.casefold()}" != key:
            item["next_action"] = "Review the identifier with its provider"
            continue
        lookups.append((item, key))
    size = min(limits["routes"], limits["total_records"])
    for start in range(0, len(lookups), size):
        batch = lookups[start:start+size]
        routes = []
        for index, (item, key) in enumerate(batch, start + 1):
            route_id = f"lookup-{index}"
            item["lookup_route"] = route_id
            routes.append({"id": route_id, "source": "pubmed", "query": key, "limit": 1})
        yield validate_plan({"schema_version": 1, "question": "Known identifiers absent from the observed inventory",
                             "scope_note": "Check exact returned IDs. This is a separate lookup, outside the topic run.",
                             "routes": routes}, limits)


def inspect_inventory(manifest, selected, routes, known_ids=None):
    context = manifest.get("research_context") or {}
    ref = context.get("candidates.json")
    inventory = selected
    if ref:
        # load_manifest has checked the digest of this sidecar.
        inventory = _candidate_map(PaperRecord.from_dict(r) for r in read_json(ref["path"])["records"])
        if not selected.keys() <= inventory.keys():
            raise ValueError("Selected candidate missing from the frozen inventory")
        if "selected_candidate_ids" in context and list(selected) != context["selected_candidate_ids"]:
            raise ValueError("Selected IDs differ from the frozen queue")
    selection = manifest.get("source_status", {}).get("selection", {})
    planning = selection.get("coverage_planning", {})
    additive = planning.get("mode") == "additive"
    original = {s["route_id"] for s in planning.get("route_strategies", []) if s["strategy"] == "original"}
    appended = {s["route_id"] for s in planning.get("route_strategies", []) if s["strategy"] == "native_broad"}
    hits, aliases = {}, defaultdict(set)
    counts, exclusive = Counter(), Counter()
    for ident, record in inventory.items():
        route_ids = {hit["route_id"] for hit in record.extra.get("discovery_hits", [])}
        hits[ident] = sorted(route_ids)
        counts.update(route_ids)
        if len(route_ids) == 1:
            exclusive.update(route_ids)
        if known_ids:
            for key in record.identity_keys:
                if not key.startswith("title:"):
                    aliases[key].add(ident)
    for route in routes:
        key = route["route_id"]
        route["inventory_hits"] = counts[key] if ref else None
        route["exclusive_inventory_hits"] = exclusive[key] if ref else None
    result = {"scope": "candidates" if ref else "selected_only",
              "inventory_records": len(inventory) if ref else None,
              "inventory_outside_current_selection": len(inventory) - len(selected) if ref else None,
              "without_abstract": sum(not (r.abstract or "").strip() for r in inventory.values()),
              "unattributed_records": sum(not found for found in hits.values())}
    if additive and ref:
        groups = Counter()
        for found in hits.values():
            old, new = bool(original.intersection(found)), bool(appended.intersection(found))
            groups["both" if old and new else "original_only" if old else
                   "complementary_only" if new else "unattributed"] += 1
        result["additive_overlap"] = {name: groups[name] for name in
                                      ("original_only", "both", "complementary_only", "unattributed")}
    if not known_ids:
        return result
    values = read_json(known_ids)
    if not isinstance(values, list) or not values:
        raise ValueError("Known IDs must be a nonempty JSON list")
    keys = list(dict.fromkeys(_known_key(value) for value in values))
    decisions, outcomes, unique = {}, [], set()
    screened = bool(manifest.get("screening_ledger") or manifest.get("settings", {}).get("selection"))
    for key in keys:
        found = sorted(aliases[key])
        row = {"identifier": key, "candidate_ids": found}
        if not found:
            status = "not_observed" if ref else "unknown_outside_selection"
        elif len(found) > 1:
            status = "ambiguous"
        else:
            ident = found[0]
            record = inventory[ident]
            unique.add(ident)
            row.update(title=record.title, route_ids=hits[ident])
            if ident in selected:
                status = "selected"
            elif record.extra.get("queue_eligible") is False:
                status = "filtered"
            elif screened or record.extra.get("screening", {}).get("decision") == "exclude":
                status = "outside_screened_selection"
            elif record.extra.get("identity_conflict") or record.extra.get("queue_eligible") is not True:
                status = "review_required"
            else:
                status = "outside_queue"
                decisions.setdefault(ident, {"candidate_id": ident, "decision": "uncertain",
                    "reason": "Known identifier outside the queue. Assess relevance from the article.",
                    "basis": key, "actor": "run-check"})
        row["status"] = status
        outcomes.append(row)
    result["known"] = {"input_sha256": sha256_file(Path(known_ids)), "input_count": len(values),
        "unique_identifiers": len(keys), "identifier_status_counts": dict(Counter(r["status"] for r in outcomes)),
        "unique_unambiguous_records": len(unique), "unique_selected_records": len(unique.intersection(selected)),
        "items": outcomes, "assessment_decisions": list(decisions.values())}
    return result
