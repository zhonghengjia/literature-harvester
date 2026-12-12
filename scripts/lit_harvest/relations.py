"""Explicit one-hop citation discovery with immutable parent and page checkpoints."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import quote
from .downloader import sha256_file, user_agent
from .models import PaperRecord, normalize_doi, normalize_pmcid, normalize_pmid, normalize_work_alias
from .pipeline import load_manifest, new_manifest, save_manifest, create_run_dir, merge_records, effective_contact_email
from .query_plan import candidate_id
from .settings import make_client, positive, section
from .sources import openalex_record, openalex_page, openalex_next


class SeedIdentityError(ValueError):
    """Do not expand a different work even if the provider returned HTTP 200."""


def _work_id(value):
    match = re.fullmatch(r"(?:https?://openalex\.org/)?(W[1-9][0-9]*)/?", str(value or ""), re.I)
    return match[1].upper() if match else ""


def _resolve_seed(record, client, params):
    direct = _work_id(record.openalex_id)
    if direct:
        return direct
    if record.doi:
        lookup = "https://doi.org/" + quote(record.doi, safe="/")
        required = "doi"
    elif record.pmid:
        lookup, required = "pmid:" + record.pmid, "pmid"
    elif record.pmcid:
        lookup, required = "pmcid:" + record.pmcid, "pmcid"
    else:
        raise SeedIdentityError("Seed needs an OpenAlex ID, DOI, PMID or PMCID")
    entity = client.get_json("https://api.openalex.org/works/" + lookup,
                             {**params, "select": "id,doi,ids"})
    if not isinstance(entity, dict) or not isinstance(entity.get("ids", {}), dict):
        raise SeedIdentityError("Malformed seed lookup")
    ids = entity.get("ids", {})
    ident = _work_id(entity.get("id"))
    if not ident or (ids.get("openalex") and _work_id(ids["openalex"]) != ident):
        raise SeedIdentityError("Invalid OpenAlex seed ID")
    for field, normalize in (("doi", normalize_doi), ("pmid", normalize_pmid), ("pmcid", normalize_pmcid)):
        expected = getattr(record, field)
        if not expected:
            continue
        observed = {normalize(row[field]) for row in (entity, ids) if row.get(field)}
        if (observed or field == required) and observed != {expected}:
            raise SeedIdentityError("Unconfirmed or conflicting seed identity")
    return ident


def expand(manifest_path, output_dir, config, *, seeds, direction="both", max_pages=5,
           max_results=500, resume_state=None, client=None, env=None):
    positive(max_pages, "max_pages")
    positive(max_results, "max_results")
    if direction not in {"both", "referenced", "citing"} or not seeds or len(set(seeds)) != len(seeds):
        raise ValueError("Use unique explicit seeds and a supported direction")
    parent_path = Path(manifest_path).resolve()
    parent, population = load_manifest(parent_path)
    parent_hash = sha256_file(parent_path)
    selected = []
    for seed in seeds:
        matches = [r for r in population if (not seed.startswith("title:") and normalize_work_alias(seed) in r.identity_keys)
                   or seed in {candidate_id(r), r.extra.get("candidate_id")}]
        if len(matches) != 1:
            raise ValueError("Each seed must identify exactly one parent record")
        selected.append(matches[0])
    if len({candidate_id(r) for r in selected}) != len(selected):
        raise ValueError("Seed aliases must not select the same work twice")
    contract = {"parent_manifest_sha256": parent_hash, "seeds": seeds, "direction": direction}
    state = {"schema_version": 1, "contract": contract, "records": [], "edges": [], "routes": {}}
    if resume_state:
        state = json.loads(Path(resume_state).read_text(encoding="utf-8"))
        if state.get("schema_version") != 1 or state.get("contract") != contract:
            raise ValueError("Expansion continuation must use the same frozen parent, seeds and direction")
    directory = create_run_dir("citation-expansion", config, output_dir)
    env = os.environ if env is None else env
    client = client or make_client(config, user_agent=user_agent(effective_contact_email(config, env)))
    params = {"api_key": env.get("OPENALEX_API_KEY", ""), "mailto": effective_contact_email(config, env)}
    directions = ["referenced", "citing"] if direction == "both" else [direction]
    records = [PaperRecord.from_dict(r) for r in state["records"]]

    def checkpoint():
        state["records"] = [r.to_dict() for r in records]
        save_manifest(directory / "expansion-state.json", state)

    for seed, record in zip(seeds, selected):
        # Resolve once for both directions. A saved cursor is only meaningful
        # for the same work. Recheck an external mapping when resuming.
        ident = None
        resolution_error = None
        for side in directions:
            key = seed + "/" + side
            route = state["routes"].setdefault(key, {"cursor": "*", "seen_cursors": [], "count": 0, "status": "pending"})
            if route["status"] == "complete":
                continue
            if not section(config, "sources")["openalex"]:
                route["status"] = "disabled"
                checkpoint()
                continue
            try:
                if resolution_error:
                    raise resolution_error
                if ident is None:
                    try:
                        ident = _resolve_seed(record, client, params)
                        for direction_name in directions:
                            saved = state["routes"].get(seed + "/" + direction_name, {})
                            if saved.get("openalex_id") and _work_id(saved["openalex_id"]) != ident:
                                raise SeedIdentityError("Seed mapping changed since the last page")
                    except Exception as exc:
                        resolution_error = exc
                        raise
                route["openalex_id"] = ident
                received = 0
                for _ in range(max_pages):
                    if received >= max_results:
                        break
                    cursor = route["cursor"]
                    paging = openalex_page(params, cursor, route["count"], min(100, max_results-received), route)
                    response = client.get_json("https://api.openalex.org/works", {**params,
                        "filter": ("cited_by:" if side == "referenced" else "cites:") + ident,
                        **paging})
                    if not isinstance(response, dict) or not isinstance(response.get("results"), list) or not isinstance(response.get("meta"), dict):
                        raise ValueError("Malformed citation page")
                    items = response["results"]
                    total = response["meta"].get("count")
                    if type(total) is int and total >= 0:
                        route.setdefault("reported_total", total)
                    next_cursor = openalex_next(response["meta"], route, route["count"], len(items))
                    short_page = not next_cursor and route["count"] + len(items) < route.get("reported_total", 0)
                    if len(items) > paging["per_page"] or (next_cursor is not None and not isinstance(next_cursor, str)):
                        raise ValueError("Invalid citation page size or cursor")
                    if next_cursor and (next_cursor == cursor or next_cursor in route["seen_cursors"]):
                        raise ValueError("Citation cursor repeated")
                    additions, edges = [], []
                    for item in items:
                        if not isinstance(item, dict) or not _work_id(item.get("id")):
                            raise ValueError("Invalid cited work ID")
                        candidate = openalex_record(item)
                        if candidate is None:
                            raise ValueError("Citation record has no usable title")
                        cid = candidate_id(candidate)
                        edge = {"seed": seed, "candidate_id_at_discovery": cid, "candidate_ids": candidate.identity_keys,
                                "direction": side, "source": "openalex"}
                        if edge not in state["edges"] and edge not in edges:
                            edges.append(edge)
                        candidate.extra["citation_parent"] = candidate_id(record)
                        additions.append(candidate)
                    # Use the established merge policy, never a new title/fuzzy matcher.
                    records = merge_records(records + additions)
                    state["edges"].extend(edges)
                    if short_page:
                        # Preserve usable evidence, but keep the last cursor
                        # and its pre-page count so continuation can retry it.
                        route["unconfirmed_page_rows"] = len(items)
                        raise ValueError("Citation page ended before the reported total")
                    received += len(items)
                    route["count"] += len(items)
                    route["seen_cursors"].append(cursor)
                    route["cursor"] = next_cursor
                    route["status"] = "complete" if not next_cursor else "partial_budget"
                    route.pop("error_type", None)
                    route.pop("http_status", None)
                    route.pop("retry_at", None)
                    route.pop("unconfirmed_page_rows", None)
                    checkpoint()
                    if not next_cursor:
                        break
            except Exception as exc:
                route.update(status="error", error_type=getattr(exc, "code", type(exc).__name__))
                if getattr(exc, "status", None):
                    route["http_status"] = exc.status
                if getattr(exc, "retry_at", None):
                    route["retry_at"] = exc.retry_at
                checkpoint()
    checkpoint()
    for record in records:
        record.extra["candidate_id"] = candidate_id(record)
    result = new_manifest("Citation expansion of " + parent.get("query", ""), records, state["routes"],
                          {"one_hop": True, "max_pages_per_route": max_pages, "max_results_per_route": max_results})
    result["lineage"] = {**contract, "parent_run_id": parent.get("run_id"), "parent_manifest": str(parent_path),
        "expansion_state": str(directory / "expansion-state.json"), "state_sha256": sha256_file(directory / "expansion-state.json"),
        "reference_list_exhaustive": False, "new_seeds_require_explicit_new_run": True}
    save_manifest(directory / "manifest.json", result)
    return directory, result
