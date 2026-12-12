"""Offline coverage, recovery, citation and article ownership regressions."""
import copy
import hashlib
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from lit_harvest import pipeline, reading, relations, sources
from lit_harvest.article_document import element_locator, jats_document
from lit_harvest.object_document import parse_object
from lit_harvest.fulltext import FullTextError
from lit_harvest.inventory import inspect_inventory, recovery_plans
from lit_harvest.models import PaperRecord, normalize_pmcid
from lit_harvest.query_plan import candidate_id
from lit_harvest.run_check import check_run
from literature_harvester import main
from test_approved_060 import FakeClient, page
from test_objects_080 import office
from test_reading_upgrade import make_pdf, record, plan, xml


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = copy.deepcopy(pipeline.DEFAULT_CONFIG)
        self.config["content"].update(ocr="off", fetch_assets=False)
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("offline")))

    def manifest(self, records):
        path = self.root / "manifest.json"
        pipeline.save_manifest(path, pipeline.new_manifest("chloride", records, {}, {}))
        return path

    def save(self, name, value):
        path = self.root / name
        reading.write_json(path, value)
        return path

    def invoke(self, command, out, *options, expected=0):
        with redirect_stdout(StringIO()) as stream:
            self.assertEqual(main([command, *map(str, options), "--output-dir", str(self.root / out)]), expected)
        return json.loads(stream.getvalue())

    def discovery(self):
        def search(source, query, *args, **kwargs):
            rows = [record("a", pmid="10001"), record("b", pmid="10002")]
            return rows if source == "pubmed" else rows[:1]
        with patch.object(pipeline, "_search_one", side_effect=search):
            directory, _, _ = pipeline.run_pipeline("chloride", self.config, 1, self.root / "search",
                                                    False, env={}, query_plan=plan(), original_only=True)
        return directory / "manifest.json"

    def test_known_recovery_is_uncertain_and_separate(self):
        parent = self.discovery()
        before = parent.read_bytes()
        known = self.save("ids.json", ["pmid:10001", "PMID:10001", "pmid:10002", "doi:10.1234/B", "pmid:99999"])
        summary = self.invoke("run-check", "trace", "--manifest", parent, "--known-ids", known)
        result = reading.read_json(summary["report"])
        self.assertEqual(result["inventory"]["known"]["unique_unambiguous_records"], 2)
        self.assertEqual(summary["known_id_status_counts"], {"selected": 1, "outside_queue": 2, "not_observed": 1})
        self.assertEqual([r["exclusive_inventory_hits"] for r in result["search_routes"]], [1, 0])
        self.assertEqual(reading.read_json(summary["lookup_plans"][0])["routes"][0]["query"], "pmid:99999")
        screen = self.invoke("screen", "queue", "--manifest", parent, "--decisions",
                             summary["proposed_assessment"], "--include-uncertain")
        self.assertEqual((screen["selected_for_reading"], screen["included"], screen["uncertain_for_assessment"]), (1, 0, 1))
        reviewed = check_run(screen["manifest"], known_ids=known)
        self.assertEqual(reviewed["inventory"]["known"]["assessment_decisions"], [])
        self.assertEqual(reading.read_json(screen["manifest"])["records"][0]["pmid"], "10002")
        self.assertEqual(before, parent.read_bytes())

    def test_bad_ids_and_unavailable_inventory(self):
        parent = self.manifest([record()])
        with self.assertRaises(ValueError):
            check_run(parent, known_ids=self.save("bad.json", ["title:synthetic"]))
        report = check_run(parent, known_ids=self.save("known.json", ["pmid:91234"]))
        self.assertEqual(report["inventory"]["known"]["identifier_status_counts"], {"unknown_outside_selection": 1})

    def test_ambiguous_and_filtered_are_never_auto_queued(self):
        rows = [record("a", pmid="10000"), record("b", pmid="10000"), record("c", pmid="11111")]
        for rec in rows:
            rec.extra.update(queue_eligible=False)
        sidecar = self.save("pool.json", {"records": [r.to_dict() for r in rows]})
        manifest = {"research_context": {"candidates.json": {"path": str(sidecar)}}}
        result = inspect_inventory(manifest, {}, [], self.save("ids.json", ["pmid:10000", "pmid:11111"]))
        self.assertEqual(result["known"]["identifier_status_counts"], {"ambiguous": 1, "filtered": 1})
        self.assertEqual(result["known"]["assessment_decisions"], [])

    def test_additive_overlap_counts_each_candidate_once(self):
        def search(source, query, *args, **kwargs):
            extra = "a" if "Title/Abstract" in query or "TITLE_ABS" in query else "b"
            return [record("z"), record(extra)]
        with patch.object(pipeline, "_search_one", side_effect=search):
            folder, _, _ = pipeline.run_pipeline("test", self.config, 1, self.root / "add",
                                                False, env={}, query_plan=plan())
        result = check_run(folder / "manifest.json")
        self.assertEqual(result["inventory"]["additive_overlap"],
                         {"both": 1, "original_only": 1, "complementary_only": 1, "unattributed": 0})
        self.assertEqual(result["inventory"]["inventory_outside_current_selection"], 2)

    def test_lookup_plans_split_within_bounds(self):
        rows = [{"status": "not_observed", "identifier": key} for key in
                ["pmid:10001", "pmcid:pmc11111", "doi:10.1234/safe", "openalex:w555"]]
        plans = list(recovery_plans({"items": rows}, {"routes": 2, "total_records": 3}))
        self.assertEqual([len(p["routes"]) for p in plans], [2, 1])
        self.assertNotIn("lookup_route", rows[-1])

    def test_numeric_pmcid_only_in_official_article_paths(self):
        for base in ("https://www.ncbi.nlm.nih.gov/pmc/articles/", "https://pmc.ncbi.nlm.nih.gov/articles/"):
            self.assertEqual(normalize_pmcid(base + "5869346/"), "PMC5869346")
        for value in ("5869346", "https://example.org/articles/5869346", "https://europepmc.org/article/MED/5869346"):
            self.assertFalse(normalize_pmcid(value))

    def test_early_end_keeps_rows_and_reports_partial(self):
        for n in (0, 1):
            rows = [{"source": "MED", "id": "10001", "title": "Study"}][:n]
            client = FakeClient([{"hitCount": 9, "resultList": {"result": rows}}])
            out = sources.search_europe_pmc(client, "chloride", 10)
            self.assertEqual(len(out), n)
            self.assertEqual(out.source_status["status"], "partial" if n else "error")
            self.assertFalse(out.source_status["exhausted"])
        out = sources.search_europe_pmc(FakeClient([{"hitCount": 9, "resultList": {"result": rows},
                                                    "nextCursorMark": "more"}]), "chloride", 1)
        self.assertEqual(out.source_status["status"], "ok")

    def test_seed_conflicting_or_missing_doi_no_edges(self):
        parent = self.manifest([record(pmid="10001")])
        for i, extra in enumerate([{}, {"doi": "10.1234/b"}, {"doi": "10.1234/a", "ids": {"pmid": "10002"}},
                                   {"doi": "10.1234/a", "ids": {"doi": "10.1234/b"}}]):
            client = FakeClient([{"id": "W100", **extra}, page()])
            folder, result = relations.expand(parent, self.root / str(i), self.config, client=client,
                                               seeds=["pmid:10001"], env={})
            self.assertEqual(len(client.calls), 1)
            self.assertEqual(result["records"], [])
            self.assertEqual(check_run(folder / "manifest.json")["search_status_counts"], {"seed_identity_error": 2})

    def test_pmid_seed_resolved_once_for_two_directions(self):
        rec = PaperRecord("Study", pmid="10001")
        client = FakeClient([{"id": "W1", "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/10001"}}, page(), page(3)])
        _, result = relations.expand(self.manifest([rec]), self.root / "c", self.config, client=client,
                                     seeds=["pmid:10001"], env={})
        self.assertTrue(client.calls[0][0].endswith("/pmid:10001"))
        self.assertEqual([c[1]["filter"] for c in client.calls[1:]], ["cited_by:W1", "cites:W1"])
        self.assertEqual(len(result["records"]), 2)

    def test_changed_seed_mapping_blocks_continuation(self):
        parent = self.manifest([record()])
        first = {"id": "W1", "doi": "https://doi.org/10.1234/a"}
        folder, _ = relations.expand(parent, self.root / "first", self.config, direction="citing",
            seeds=["doi:10.1234/a"], client=FakeClient([first, page(cursor="n")]), max_pages=1, env={})
        client = FakeClient([{**first, "id": "W4"}, page(5)])
        _, out = relations.expand(parent, self.root / "second", self.config, direction="citing",
            seeds=["doi:10.1234/a"], client=client, resume_state=folder / "expansion-state.json", env={})
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(len(out["records"]), 1)
        self.assertEqual(next(iter(out["source_status"].values()))["error_type"], "SeedIdentityError")

    def test_short_citation_page_preserves_rows_and_retry_cursor(self):
        response = page()
        response["meta"]["count"] = 3
        _, result = relations.expand(self.manifest([record(openalex_id="W1")]), self.root / "short", self.config,
            seeds=["openalex:W1"], direction="citing", client=FakeClient([response]), env={})
        self.assertEqual(len(result["records"]), 1)
        route = next(iter(result["source_status"].values()))
        self.assertEqual((route["status"], route["cursor"], route["unconfirmed_page_rows"]), ("error", "*", 1))

    def test_anonymous_openalex_position_survives_budget_changes(self):
        from lit_harvest.http import HttpError
        status = {"reported_total": 12001}
        for offset, budget in ((100, 1), (3, 100), (600, 53), (9999, 100)):
            params = sources.openalex_page({}, "next", offset, budget, status)
            self.assertEqual((params["page"]-1) * params["per_page"], offset)
            self.assertLessEqual(params["per_page"], budget)
            self.assertLessEqual(params["page"] * params["per_page"], 10000)
        with self.assertRaises(HttpError):
            sources.openalex_page({}, "offset:10000", 10000, 100, status)
        keyed = sources.openalex_page({"api_key": "test"}, "next", 100, 10, status)
        self.assertEqual(keyed, {"cursor": "next", "per_page": 10})

    def test_real_count_switches_to_numbered_pages_and_stops(self):
        first, second = page(1, "next"), page(2)
        first["meta"]["count"] = second["meta"]["count"] = 2
        client = FakeClient([first, second])
        out = sources.search_openalex(client, "chloride", 5)
        self.assertEqual(client.calls[1][1]["page"], 2)
        self.assertNotIn("cursor", client.calls[1][1])
        self.assertEqual([r.openalex_id for r in out], ["W1", "W2"])
        self.assertTrue(out.source_status["exhausted"])
        first["meta"]["count"] = 1
        one = FakeClient([first])
        out = sources.search_openalex(one, "test", 5)
        self.assertTrue(out.source_status["exhausted"])
        self.assertEqual(len(one.calls), 1)

    def test_swapped_content_detected_and_only_bad_rows_repaired(self):
        rows = [make_pdf(self.root / (k + ".pdf"), record(k)) for k in "abc"] + [record("d")]
        parent = self.manifest(rows)
        _, first = reading.prepare_content(parent, self.root / "first", self.config, local_only=True, env={})
        a, b, good, unavailable = first["records"]
        for key in ("document", "document_sha256"):
            a[key], b[key] = b[key], a[key]
        index = self.save("rotated.json", first)
        before = (parent.read_bytes(), index.read_bytes())
        self.invoke("run-check", "audit", "--manifest", parent, "--content-index", index, expected=2)
        result = reading.read_json(self.root / "audit/run-check.json")
        self.assertEqual(result["content_status_counts"]["content_integrity_error"], 2)
        self.assertEqual(result["content_summary"]["verified_documents"], 1)
        with self.assertRaises(ValueError):
            reading.prepare_content(parent, self.root / "unsafe", self.config, resume_index=index, local_only=True)
        self.assertFalse((self.root / "unsafe").exists())
        with patch.object(reading, "acquire_document", wraps=reading.acquire_document) as acquire:
            _, repaired = reading.prepare_content(parent, self.root / "repair", self.config,
                resume_index=index, repair_invalid=True, local_only=True, env={})
            self.assertEqual(acquire.call_count, 2)
        self.assertEqual(repaired["records"][2:], [good, unavailable])
        self.assertEqual(repaired["metrics"]["recovered_invalid_records"], 2)
        self.assertEqual(repaired["metrics"]["reused_records"], 1)
        checked = check_run(parent, self.root / "repair/content-index.json")
        self.assertEqual(checked["content_summary"]["verified_documents"], 3)
        self.assertEqual(checked["content_summary"]["with_pdf_text"], 3)
        self.assertEqual(before, (parent.read_bytes(), index.read_bytes()))

    def test_repair_rejects_incomplete_index_and_duplicate_ids(self):
        parent = self.manifest([record()])
        for i, rows in enumerate([[], [{"candidate_id": candidate_id(record()), "status": "pending_budget"}]*2]):
            idx = self.save(f"index{i}.json", {"schema_version": 1,
                "source_manifest_sha256": reading.sha256_file(parent), "records": rows})
            with self.assertRaises(ValueError):
                reading.prepare_content(parent, self.root / "bad", self.config,
                                        resume_index=idx, repair_invalid=True, local_only=True)
        with self.assertRaises(ValueError):
            reading.prepare_content(parent, self.root / "bad", self.config, repair_invalid=True, local_only=True)

    def epmc(self):
        return {"source": "MED", "id": "10001", "pmid": "10001", "pmcid": "PMC123",
                "doi": "10.1234/a", "isOpenAccess": "Y", "inEPMC": "Y", "license": "cc by"}

    def test_verified_europe_pmc_xml_after_cloud_failure(self):
        rec = record(pmcid="PMC123", pmid="10001")
        parent = self.manifest([rec])
        client = FakeClient([{"hitCount": 1, "resultList": {"result": [self.epmc()]}}])
        url = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML"
        with patch.object(reading, "HttpClient", return_value=client), \
             patch.object(reading, "resolve_pmc_candidates", side_effect=OSError), \
             patch.object(reading, "_fetch_bounded", return_value=(xml(), url, "")) as fetch:
            folder, first = reading.prepare_content(parent, self.root / "read", self.config, env={})
        self.assertEqual(fetch.call_args.args[1], url)
        self.assertEqual(first["metrics"]["extracted_records"], 1)
        result = check_run(parent, folder / "content-index.json")["records"][0]["content"]
        self.assertEqual(result["source"], "europe_pmc")
        self.assertEqual(result["tables_with_text_cells"], 1)
        self.assertEqual(result["supplement_elements"], 1)
        self.assertGreater(result["body_paragraph_chars"], 400)
        self.assertEqual(result["evidence_use"], "status_unknown")

    def test_wrong_or_unverified_europe_pmc_never_proposes_text(self):
        rec = record(pmcid="PMC123", pmid="10001")
        for changes in ({"id": "10002"}, {"doi": "10.1234/b"}, {"pmcid": "PMC321"},
                        {"isOpenAccess": "N"}, {"inEPMC": "N"}, {"license": ""}, {"source": "PPR"}):
            client = FakeClient([{"hitCount": 1, "resultList": {"result": [{**self.epmc(), **changes}]}}])
            self.assertEqual(list(reading._jats_candidates(rec, [], client, self.config, [])), [])
        self.config["sources"]["europe_pmc"] = False
        client = FakeClient([])
        self.assertEqual(list(reading._jats_candidates(rec, [], client, self.config, [])), [])
        self.assertEqual(client.calls, [])

    def test_cloud_success_does_not_trigger_another_lookup(self):
        client = FakeClient([])
        options = reading._jats_candidates(record(pmid="10001", pmcid="PMC123"), [{"source": "cloud"}],
                                          client, self.config, [])
        self.assertEqual(next(options)["source"], "cloud")
        self.assertEqual(client.calls, [])

    def test_jats_conflicting_pmid_and_empty_cells(self):
        rec = record(pmcid="PMC123", pmid="10001")
        with self.assertRaises(FullTextError):
            jats_document(xml().replace(b"<article-meta>", b'<article-meta><article-id pub-id-type="pmid">10002</article-id>'), rec)
        empty = xml().replace(b"Group", b" ").replace(b"mmol/L", b" ").replace(b"117.2", b" ")
        doc = jats_document(empty.replace(b">A</td>", b"> </td>"), rec)
        self.assertIn("table_has_no_parsed_cells", [gap["reason"] for gap in doc["gaps"]])

    def test_legacy_xml_only_counts_body_paths(self):
        rec = record(pmcid="PMC123")
        parent = self.manifest([rec])
        path = self.root / "source.xml"
        path.write_bytes(xml())
        doc = jats_document(xml(), rec)
        doc["source"] = {"artifact": str(path)}
        for element in doc["elements"]:
            element.pop("content_role")
        body_length = sum(len(e["text"]) for e in doc["elements"] if e["kind"] == "paragraph"
                          and e["xml_path"].startswith("/article[1]/body[1]/"))
        doc["elements"].append({"id": "e99999", "kind": "paragraph", "text": "Abstract only",
                                "xml_path": "/article[1]/front[1]/article-meta[1]/abstract[1]/p[1]"})
        saved = self.save("doc.json", doc)
        index = self.save("index.json", {"schema_version": 1, "source_manifest_sha256": reading.sha256_file(parent),
            "records": [{"candidate_id": candidate_id(rec), "status": "extracted", "document": str(saved),
                         "document_sha256": reading.sha256_file(saved)}]})
        result = check_run(parent, index)["records"][0]["content"]
        self.assertEqual(result["identity_binding"], "legacy_identifiers")
        self.assertEqual(result["body_paragraph_chars"], body_length)
        self.assertGreater(body_length, 400)

    def test_unbound_document_is_excluded_and_separately_flagged(self):
        rec = record()
        parent = self.manifest([rec])
        src = self.root / "source.xml"
        src.write_bytes(b"unverified legacy file")
        doc = self.save("legacy.json", {"format": "jats", "source": {"artifact": str(src)},
            "source_sha256": reading.sha256_file(src), "elements": [], "coverage": {}, "gaps": []})
        idx = self.save("index.json", {"schema_version": 1, "source_manifest_sha256": reading.sha256_file(parent),
            "records": [{"candidate_id": candidate_id(rec), "status": "extracted", "document": str(doc),
                         "document_sha256": reading.sha256_file(doc)}]})
        result = self.invoke("run-check", "check", "--manifest", parent, "--content-index", idx, expected=2)
        self.assertEqual(result["content_summary"]["verified_documents"], 0)
        content = reading.read_json(result["report"])["records"][0]["content"]
        self.assertTrue(content["ownership_action"])
        with self.assertRaises(ValueError):
            reading.prepare_content(parent, self.root / "bad", self.config, resume_index=idx, local_only=True)

    def test_page_resume_after_small_initial_citation_budget(self):
        parent = self.manifest([record(openalex_id="W1")])
        first, second = page(2, "cursor"), page(3)
        first["meta"]["count"] = second["meta"]["count"] = 2
        folder, _ = relations.expand(parent, self.root / "begin", self.config, client=FakeClient([first]),
                                    seeds=["openalex:W1"], direction="citing", max_results=1, env={})
        client = FakeClient([second])
        _, result = relations.expand(parent, self.root / "end", self.config, client=client,
                                     seeds=["openalex:W1"], direction="citing", max_results=100,
                                     resume_state=folder / "expansion-state.json", env={})
        self.assertEqual(client.calls[0][1]["page"], 2)
        self.assertEqual(len(result["records"]), 2)
        self.assertEqual(result["source_status"]["openalex:W1/citing"]["status"], "complete")

    def test_declared_zip_members_have_hash_and_source_locators(self):
        raw = b"group,chloride\nA,110"
        bundle = office({"results/table.csv": raw, "nested.zip": office({"x.txt": b"text"}),
                         "script.js": b"untrusted", "other.txt": b"PK endpoint"})
        parsed = parse_object(bundle, name="s001.zip")
        self.assertEqual(parsed["format"], "zip")
        self.assertEqual(len(parsed["elements"]), 2)
        self.assertEqual(len(parsed["gaps"]), 2)
        table = parsed["elements"][0]
        table["id"] = "e00009"
        loc = element_locator({"source_sha256": "a" * 64}, table)
        self.assertEqual(loc["archive_member"], "results/table.csv")
        self.assertEqual(loc["member_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(table["rows"][1][1]["text"], "110")

    def test_rejected_zip_members_are_never_accepted_as_text(self):
        for files in ({"../out.txt": b"data"}, {"C:/out.txt": b"data"}, {"empty.csv": b",\n,"},
                      {"fake.txt": office({"other.txt": b"nested"})}, {"s.pdf": b"not a document"},
                      {"code.js": b"script"}, {"vbaProject.bin": b"x", "data.csv": b"1,2"}):
            with self.subTest(names=list(files)), self.assertRaises(FullTextError):
                parse_object(office(files), name="declared.zip")
        packed = office({"a.txt": b"a" * 2000, "b.txt": b"b" * 2000})
        with self.assertRaises(FullTextError):
            parse_object(packed, name="declared.zip", max_bytes=3000)
        with self.assertRaises(FullTextError):
            parse_object(office({"a.txt": b"test"}), name="untitled")

    def test_zip_pdf_reads_successful_pages_without_adding_papers(self):
        path = self.root / "s.pdf"
        make_pdf(path, record(), blank_second=True)
        out = parse_object(office({"s.pdf": path.read_bytes()}), name="supp.zip")
        self.assertEqual(len(out["elements"]), 1)
        self.assertEqual(out["elements"][0]["page"], 1)
        self.assertEqual(out["elements"][0]["content_role"], "supplement")
        self.assertIn("object_page_without_text", {gap["reason"] for gap in out["gaps"]})
