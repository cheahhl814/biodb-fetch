#!/usr/bin/env python3
"""Offline test for scripts/mgnify_fetch.py (MGnify API v2 under the manifest.tsv contract).

Runs with plain `python3 -I test-data/test_mgnify.py` — no network, no pytest:
requests is mocked, the shared store and outdir are temp dirs, and the canned payloads are
the shapes API v2 returns (spec read + live spot-checks, 2026-12-02, page_size<=5):

  /studies/?biome_lineage=...      -> {"count": int, "items": [...]}   (no next/previous)
  /studies/MGYS...                 -> study object
  /studies/MGYS.../analyses/       -> {"count", "items": [analysis]}
  /samples/SAMN.../runs/           -> {"count", "items": [run]}        (no sample->analyses)
  /runs/SRR.../analyses/           -> {"count", "items": [analysis]}
  /analyses/MGYA...                -> detail with embedded `downloads`
  https://ftp.ebi.ac.uk/...        -> the result file itself
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import mgnify_fetch as mg  # noqa: E402

BASE = mg.BASE
FTP = "https://ftp.ebi.ac.uk/pub/databases/metagenomics/mgnify_results/EXAMPLE"

STUDY = {"accession": "MGYS000000001", "ena_accessions": ["PRJNA1"], "title": "Study A",
         "biome": {"biome_name": "Soil", "lineage": "root:Environmental:Terrestrial:Soil"},
         "updated_at": "2026-01-01T00:00:00Z", "metadata": {"study_title": "Study A"}}
STUDY2 = {**STUDY, "accession": "MGYS000000002",
          "biome": {"biome_name": "Mammals", "lineage": "root:Host-associated:Mammals"}}
ANALYSIS = {"accession": "MGYA000000001", "study_accession": "MGYS000000001",
            "experiment_type": "Amplicon", "pipeline_version": "V5",
            "run": {"accession": "SRR0000001", "sample_accession": "SAMN00000001",
                    "study_accession": "MGYS000000001", "experiment_type": "Amplicon"},
            "sample": {"accession": "SAMN00000001", "sample_title": "sample A"},
            "assembly": None}
RUN = {"accession": "SRR0000001", "sample_accession": "SAMN00000001",
       "study_accession": "MGYS000000001", "experiment_type": "Amplicon"}
TSV = b"#SampleID\tSSU\nSRR0000001\tsk__Bacteria\n"
GZ = gzip.compress(b">SRR0000001\nACGTACGT\n", mtime=0)


def detail(pipeline="V5", downloads=None, size=None, extra=None):
    """An /analyses/{MGYA} detail page (downloads embedded; no `path` key, like live v2)."""
    files = downloads if downloads is not None else [
        {"file_type": "tsv", "download_type": "Taxonomic analysis", "download_group": "all",
         "alias": "OTU.tsv", "file_size_bytes": size, "url": f"{FTP}/taxonomy/OTU.tsv",
         "short_description": "OTU table", "long_description": "OTU table"},
        {"file_type": "tsv", "download_type": "Taxonomic analysis", "download_group": "all",
         "alias": "OTU_MAPSeq.tsv", "file_size_bytes": size,
         "url": f"{FTP}/taxonomy/OTU_MAPSeq.tsv",
         "short_description": "mapseq", "long_description": "mapseq"},
        {"file_type": "fasta", "download_type": "Sequence data", "download_group": "all",
         "alias": "reads.fasta.gz", "file_size_bytes": len(GZ),
         "url": f"{FTP}/sequence/reads.fasta.gz",
         "short_description": "reads", "long_description": "reads"},
    ]
    body = {**ANALYSIS, "downloads": files, "pipeline_version": pipeline,
            "results_dir": FTP}
    body.update(extra or {})
    return body


class FakeResp:
    """Minimal requests.Response stand-in (status, headers, text, iter_content)."""

    def __init__(self, obj=None, body=None, status=200, ctype="application/json",
                 headers=None):
        self.status_code = status
        raw = json.dumps(obj).encode("utf-8") if obj is not None else (body or b"")
        self.content = raw
        self.text = raw.decode("utf-8", "replace")
        self.headers = {"Content-Type": ctype}
        self.headers.update(headers or {})

    def iter_content(self, size=1 << 20):
        for start in range(0, len(self.content), size):
            yield self.content[start:start + size]

    def close(self):
        pass


class FakeSession:
    """Page/detail/payload router; records every call."""

    def __init__(self, pages=None, details=None, payloads=None, heads=None,
                 responses=None, payload_responses=None, infinite=None, fail_first=None):
        self.calls = []
        self.pages = pages or {}               # (url, page) -> object
        self.details = details or {}           # url -> object
        self.payloads = payloads or {}         # url -> bytes
        self.heads = heads or {}               # url -> Content-Length
        self.responses = responses or {}       # url -> FakeResp (non-stream override)
        self.payload_responses = payload_responses or {}  # url -> FakeResp (stream override)
        self.infinite = infinite or {}         # url -> object (same body for every page)
        self.fail_first = dict(fail_first or {})  # url -> remaining 429s

    def get(self, url, headers=None, params=None, stream=False, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "stream": stream})
        if self.fail_first.get(url, 0) > 0:
            self.fail_first[url] -= 1
            return FakeResp({"detail": "rate limited"}, status=429,
                            headers={"Retry-After": "7"})
        if stream:
            if url in self.payload_responses:
                return self.payload_responses[url]
            if url in self.payloads:
                return FakeResp(body=self.payloads[url], ctype="application/octet-stream",
                                headers={"Content-Length": str(len(self.payloads[url]))})
            raise AssertionError(f"unexpected payload URL: {url}")
        if url in self.responses:
            return self.responses[url]
        if url in self.infinite:
            return FakeResp(self.infinite[url])
        page = int((params or {}).get("page", 1))
        if url in self.details:
            return FakeResp(self.details[url])
        if (url, page) in self.pages:
            return FakeResp(self.pages[(url, page)])
        raise AssertionError(f"unexpected URL: {url} page={page}")

    def head(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "params": {}, "stream": "HEAD"})
        if url in self.heads:
            return FakeResp(body=b"", ctype="application/octet-stream",
                            headers={"Content-Length": str(self.heads[url])})
        return FakeResp(body=b"<html>404</html>", status=404, ctype="text/html")

    def stream_calls(self):
        return [c["url"] for c in self.calls if c["stream"] is True]

    def page_calls(self):
        return [c for c in self.calls if c["stream"] is False]


class NoRateLimiter:
    def __init__(self, *a, **k):
        pass

    def wait(self):
        pass


def read_manifest(path):
    with open(path, encoding="utf-8") as fh:
        lines = [line.rstrip("\n").split("\t") for line in fh if line.strip()]
    return lines[0], [dict(zip(lines[0], row)) for row in lines[1:]]


def read_jsonl(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


class MgnifyFetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mgnify-")
        self.out = os.path.join(self.tmp, "out")
        self.store = os.path.join(self.tmp, "store")
        self._env = mock.patch.dict(os.environ, {"BIODB_FETCH_STORE": self.store})
        self._env.start()
        self._rate = mock.patch.object(mg, "RateLimiter", NoRateLimiter)
        self._rate.start()

    def tearDown(self):
        self._rate.stop()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _main(self, argv, session):
        with mock.patch.object(mg.requests, "Session", return_value=session):
            return mg.main(argv + ["--outdir", self.out])

    def _manifest(self):
        return read_manifest(os.path.join(self.out, "manifest.tsv"))

    # ------------------------------------------------------------------ studies
    def test_studies_biome_paginates_and_writes_manifest(self):
        url = f"{BASE}/studies/"
        items = [{**STUDY, "accession": f"MGYS{1_000_000 + i:09d}"} for i in range(150)]
        session = FakeSession(pages={(url, 1): {"count": 150, "items": items[:100]},
                                     (url, 2): {"count": 150, "items": items[100:]}})
        self._main(["studies", "--biome", "root:Environmental:Terrestrial:Soil",
                    "--limit", "150"], session)
        header, rows = self._manifest()
        self.assertEqual(header[-2:], ["contract_version", "cache"])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["contract_version"], "2")
        self.assertEqual(row["source"], "mgnify-v2-studies")
        self.assertEqual(row["cache"], "miss")
        self.assertEqual(row["format"], "jsonl")
        self.assertEqual(row["accession"], "biome:root:Environmental:Terrestrial:Soil")
        self.assertIn("biome_lineage=root%3AEnvironmental", row["url"])
        self.assertIn("page_size=100", row["url"])
        payload = read_jsonl(row["path"])
        self.assertEqual(len(payload), 150)
        self.assertEqual(payload[0]["accession"], items[0]["accession"])
        self.assertEqual(row["md5"], hashlib.md5(open(row["path"], "rb").read()).hexdigest())
        self.assertTrue(os.path.exists(row["path"] + ".sha256"))
        self.assertEqual(len(session.page_calls()), 2)
        self.assertEqual(session.stream_calls(), [])

    def test_studies_limit_is_page_size_and_cache_hits(self):
        url = f"{BASE}/studies/"
        session = FakeSession(pages={(url, 1): {"count": 2, "items": [STUDY, STUDY2]}})
        self._main(["studies", "--biome", "root:Host-associated:Mammals", "--limit", "3"],
                   session)
        self.assertEqual(session.page_calls()[0]["params"]["page_size"], 3)
        _, rows = self._manifest()
        self.assertEqual(rows[0]["cache"], "miss")
        second = FakeSession()
        self._main(["studies", "--biome", "root:Host-associated:Mammals", "--limit", "3"],
                   second)
        self.assertEqual(second.calls, [])  # store hit: zero network
        _, rows = self._manifest()
        self.assertEqual([r["cache"] for r in rows], ["miss", "hit"])

    def test_studies_by_accession(self):
        url = f"{BASE}/studies/MGYS000000001"
        session = FakeSession(details={url: STUDY})
        self._main(["studies", "--accession", "MGYS000000001"], session)
        _, rows = self._manifest()
        self.assertEqual(rows[0]["source"], "mgnify-v2-study")
        self.assertEqual(rows[0]["url"], url)
        self.assertEqual(read_jsonl(rows[0]["path"])[0]["title"], "Study A")

    def test_studies_rejects_bad_biome_and_ambiguous_selector(self):
        with self.assertRaises(SystemExit) as ctx:
            self._main(["studies", "--biome", "Host-associated"], FakeSession())
        self.assertIn("start at 'root'", str(ctx.exception))
        with self.assertRaises(SystemExit) as ctx:
            self._main(["studies", "--biome", "root:Soil", "--accession", "MGYS000000001"],
                       FakeSession())
        self.assertIn("exactly one", str(ctx.exception))

    # ----------------------------------------------------------------- analyses
    def test_analyses_study_pagination_and_status(self):
        url = f"{BASE}/studies/MGYS000000001/analyses/"
        items = [{**ANALYSIS, "accession": f"MGYA{1_000_000 + i:09d}"} for i in range(150)]
        session = FakeSession(pages={(url, 1): {"count": 150, "items": items[:100]},
                                     (url, 2): {"count": 150, "items": items[100:]}})
        self._main(["analyses", "--study", "MGYS000000001"], session)
        _, rows = self._manifest()
        self.assertEqual(rows[0]["source"], "mgnify-v2-study-analyses")
        records = read_jsonl(rows[0]["path"])
        self.assertEqual(len(records), 150)
        self.assertEqual(records[0]["pipeline_version"], "V5")
        self.assertEqual(records[0]["experiment_type"], "Amplicon")
        self.assertIsNone(records[0]["status"])  # v2 exposes no status field
        self.assertEqual(records[0]["run_accession"], "SRR0000001")

    def test_analyses_sample_walks_runs_then_analyses(self):
        runs_url = f"{BASE}/samples/SAMN00000001/runs/"
        run_url = f"{BASE}/runs/SRR0000001/analyses/"
        session = FakeSession(pages={(runs_url, 1): {"count": 1, "items": [RUN]},
                                     (run_url, 1): {"count": 1, "items": [ANALYSIS]}})
        self._main(["analyses", "--sample", "SAMN00000001"], session)
        self.assertEqual([c["url"] for c in session.page_calls()], [runs_url, run_url])
        _, rows = self._manifest()
        self.assertEqual(rows[0]["source"], "mgnify-v2-sample-analyses")
        self.assertEqual(rows[0]["url"], runs_url)
        self.assertEqual(len(read_jsonl(rows[0]["path"])), 1)

    def test_analyses_requires_exactly_one_selector(self):
        with self.assertRaises(SystemExit) as ctx:
            self._main(["analyses"], FakeSession())
        self.assertIn("exactly one", str(ctx.exception))

    def test_pagination_cap_fails_loudly(self):
        url = f"{BASE}/studies/MGYS000000001/analyses/"
        session = FakeSession(infinite={url: {"count": 10 ** 9, "items": [ANALYSIS] * 100}})
        with self.assertRaises(SystemExit) as ctx:
            self._main(["analyses", "--study", "MGYS000000001"], session)
        self.assertIn("pagination cap", str(ctx.exception))
        self.assertEqual(len(session.page_calls()), mg.MAX_PAGES)

    # ---------------------------------------------------------------- downloads
    def test_downloads_listing_names_groups_types_and_sizes(self):
        url = f"{BASE}/analyses/MGYA000000001"
        session = FakeSession(details={url: detail(size=1024)})
        self._main(["downloads", "--analysis", "MGYA000000001"], session)
        _, rows = self._manifest()
        row = rows[0]
        self.assertEqual(row["source"], "mgnify-v2-analysis-downloads")
        self.assertEqual(row["format"], "jsonl")
        self.assertEqual(row["cache"], "miss")
        records = read_jsonl(row["path"])
        self.assertEqual([r["name"] for r in records],
                         ["OTU.tsv", "OTU_MAPSeq.tsv", "reads.fasta.gz"])
        self.assertEqual({r["group"] for r in records}, {"all"})
        self.assertEqual({r["type"] for r in records},
                         {"Taxonomic analysis", "Sequence data"})
        self.assertEqual(records[0]["size"], 1024)
        self.assertEqual(records[0]["file_type"], "tsv")
        self.assertTrue(records[0]["url"].startswith(FTP))
        self.assertIsNone(records[0]["path"])  # absent in live v2, even though spec requires it

    # -------------------------------------------------------------------- fetch
    def test_fetch_miss_then_hit_with_manifest_identity(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        payload_url = f"{FTP}/taxonomy/OTU.tsv"
        session = FakeSession(details={listing_url: detail()},
                              payloads={payload_url: TSV},
                              heads={payload_url: len(TSV)})
        self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv"], session)
        _, rows = self._manifest()
        miss = [r for r in rows if r["source"] == "mgnify-v2-download"][0]
        self.assertEqual(miss["contract_version"], "2")
        self.assertEqual(miss["cache"], "miss")
        self.assertEqual(miss["accession"], "MGYA000000001/OTU.tsv")
        self.assertEqual(miss["url"], payload_url)
        self.assertEqual(miss["format"], "tsv")
        self.assertIn("pipeline=V5", miss["tool"])
        self.assertEqual(miss["md5"], hashlib.md5(TSV).hexdigest())
        self.assertEqual(miss["bytes"], str(len(TSV)))
        self.assertIn("MGYA000000001", os.path.basename(miss["path"]))
        self.assertTrue(miss["path"].startswith(os.path.join(self.store, "mgnify-v2")))
        with open(miss["path"], "rb") as fh:
            self.assertEqual(fh.read(), TSV)
        self.assertTrue(os.path.exists(miss["path"] + ".sha256"))

        second = FakeSession()
        self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv"], second)
        self.assertEqual(second.calls, [])  # listing + payload both cached
        _, rows = self._manifest()
        self.assertEqual([r["cache"] for r in rows if r["source"] == "mgnify-v2-download"],
                         ["miss", "hit"])

    def test_fetch_pipeline_change_is_a_cache_miss(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        payload_url = f"{FTP}/taxonomy/OTU.tsv"
        self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv"],
                   FakeSession(details={listing_url: detail("V5")},
                               payloads={payload_url: TSV},
                               heads={payload_url: len(TSV)}))
        # --refresh re-reads the now-V6 listing; the store identity keys on the pipeline
        self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv",
                    "--refresh"],
                   FakeSession(details={listing_url: detail("V6")},
                               payloads={payload_url: TSV},
                               heads={payload_url: len(TSV)}))
        _, rows = self._manifest()
        fetch_rows = [r for r in rows if r["source"] == "mgnify-v2-download"]
        self.assertEqual([r["cache"] for r in fetch_rows], ["miss", "miss"])
        self.assertNotEqual(fetch_rows[0]["path"], fetch_rows[1]["path"])
        self.assertIn("pipeline=V6", fetch_rows[1]["tool"])

    def test_fetch_selects_by_group_and_type(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        payload_url = f"{FTP}/sequence/reads.fasta.gz"
        session = FakeSession(details={listing_url: detail()}, payloads={payload_url: GZ})
        self._main(["fetch", "--analysis", "MGYA000000001", "--file", "all:Sequence data"],
                   session)
        _, rows = self._manifest()
        row = [r for r in rows if r["source"] == "mgnify-v2-download"][0]
        self.assertEqual(row["accession"], "MGYA000000001/reads.fasta.gz")
        self.assertEqual(row["format"], "fasta.gz")
        with open(row["path"], "rb") as fh:
            self.assertEqual(gzip.decompress(fh.read()), gzip.decompress(GZ))

    def test_fetch_ambiguous_selector_fails(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        session = FakeSession(details={listing_url: detail()})
        with self.assertRaises(SystemExit) as ctx:
            self._main(["fetch", "--analysis", "MGYA000000001",
                        "--file", "all:Taxonomic analysis"], session)
        self.assertIn("matches 2 files", str(ctx.exception))
        self.assertEqual(session.stream_calls(), [])

    def test_fetch_refuses_oversize_from_listing(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        big = mg.MAX_BYTES + 1
        session = FakeSession(details={listing_url: detail(size=big)})
        with self.assertRaises(SystemExit) as ctx:
            self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv"], session)
        self.assertIn("200 MB", str(ctx.exception))
        self.assertIn("--yes-large", str(ctx.exception))
        self.assertEqual(session.stream_calls(), [])

    def test_fetch_refuses_oversize_from_head(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        payload_url = f"{FTP}/taxonomy/OTU.tsv"
        session = FakeSession(details={listing_url: detail(size=None)},
                              heads={payload_url: mg.MAX_BYTES + 1})
        with self.assertRaises(SystemExit) as ctx:
            self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv"], session)
        self.assertIn("--yes-large", str(ctx.exception))
        self.assertEqual(session.stream_calls(), [])
        self.assertEqual([c["url"] for c in session.calls if c["stream"] == "HEAD"],
                         [payload_url])

    def test_fetch_rejects_bad_gzip(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        payload_url = f"{FTP}/sequence/reads.fasta.gz"
        session = FakeSession(details={listing_url: detail()},
                              payloads={payload_url: b"not gzip at all"})
        with self.assertRaises(SystemExit) as ctx:
            self._main(["fetch", "--analysis", "MGYA000000001",
                        "--file", "reads.fasta.gz"], session)
        self.assertIn("not gzip", str(ctx.exception))
        files = os.listdir(os.path.join(self.store, "mgnify-v2")) if os.path.isdir(
            os.path.join(self.store, "mgnify-v2")) else []
        self.assertEqual([f for f in files if f.endswith(".gz")], [])

    def test_fetch_rejects_html_and_non_200(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        payload_url = f"{FTP}/taxonomy/OTU.tsv"
        html = FakeResp(body=b"<html><body>error</body></html>", ctype="text/html")
        with self.assertRaises(SystemExit) as ctx:
            self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv"],
                       FakeSession(details={listing_url: detail(size=123)},
                                   payload_responses={payload_url: html}))
        self.assertIn("HTML page", str(ctx.exception))
        missing = FakeResp(body=b"<html>404</html>", status=404, ctype="text/html")
        with self.assertRaises(SystemExit) as ctx:
            self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv"],
                       FakeSession(details={listing_url: detail(size=123)},
                                   payload_responses={payload_url: missing}))
        self.assertIn("HTTP 404", str(ctx.exception))

    # -------------------------------------------------------------- resilience
    def test_429_retry_honours_retry_after(self):
        url = f"{BASE}/studies/MGYS000000001"
        session = FakeSession(details={url: STUDY}, fail_first={url: 1})
        with mock.patch.object(mg.time, "sleep") as sleep, \
                mock.patch.object(mg.requests, "Session", return_value=session):
            mg.main(["studies", "--accession", "MGYS000000001", "--outdir", self.out])
        sleep.assert_any_call(7.0)  # Retry-After: 7 from the 429
        _, rows = self._manifest()
        self.assertEqual(rows[0]["cache"], "miss")

    def test_download_retries_429(self):
        listing_url = f"{BASE}/analyses/MGYA000000001"
        payload_url = f"{FTP}/taxonomy/OTU.tsv"
        session = FakeSession(details={listing_url: detail()},
                              payloads={payload_url: TSV},
                              heads={payload_url: len(TSV)},
                              fail_first={payload_url: 1})
        with mock.patch.object(mg.time, "sleep") as sleep:
            self._main(["fetch", "--analysis", "MGYA000000001", "--file", "OTU.tsv"],
                       session)
        sleep.assert_any_call(7.0)
        self.assertEqual(session.stream_calls().count(payload_url), 2)

    def test_valid_empty_gzip_is_kept_with_warning(self):
        # live MGYA00545720 *_LSU.fasta.gz is a valid 30-byte gzip of 0 bytes (no LSU hits)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "empty.fasta.gz")
            with open(path, "wb") as fh:
                fh.write(gzip.compress(b"", mtime=0))
            with mock.patch.object(sys, "stderr") as err:
                mg._assert_gzip(path, "https://example.org/empty.fasta.gz")
            self.assertTrue(os.path.exists(path))
            self.assertTrue(err.write.called)

    def test_invalid_json_and_empty_body_fail_loudly(self):
        url = f"{BASE}/studies/MGYS000000001"
        broken = FakeResp(body=b"{not json", ctype="application/json")
        with self.assertRaises(SystemExit) as ctx:
            self._main(["studies", "--accession", "MGYS000000001"],
                       FakeSession(responses={url: broken}))
        self.assertIn("invalid JSON", str(ctx.exception))
        empty = FakeResp(body=b"", ctype="application/json")
        with self.assertRaises(SystemExit) as ctx:
            self._main(["studies", "--accession", "MGYS000000001"],
                       FakeSession(responses={url: empty}))
        self.assertIn("empty body", str(ctx.exception))
        html = FakeResp(body=b"<html>maintenance</html>", ctype="text/html")
        with self.assertRaises(SystemExit) as ctx:
            self._main(["studies", "--accession", "MGYS000000001"],
                       FakeSession(responses={url: html}))
        self.assertIn("HTML page", str(ctx.exception))

    def test_missing_items_key_fails_loudly(self):
        url = f"{BASE}/studies/MGYS000000001/analyses/"
        with self.assertRaises(SystemExit) as ctx:
            self._main(["analyses", "--study", "MGYS000000001"],
                       FakeSession(responses={url: FakeResp({"results": []})}))
        self.assertIn("count/items", str(ctx.exception))

    def test_connection_error_retried_then_loud(self):
        url = f"{BASE}/studies/MGYS000000001"

        class DeadSession(FakeSession):
            def get(self, *a, **k):
                raise requests.ConnectionError("connection refused")

        with mock.patch.object(mg.time, "sleep"):
            with self.assertRaises(SystemExit) as ctx:
                self._main(["studies", "--accession", "MGYS000000001"], DeadSession())
        self.assertIn("failed after 3 attempts", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
