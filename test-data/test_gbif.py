#!/usr/bin/env python3
"""Offline test for the GBIF path in scripts/occurrence_gbif.py.

Runs with plain `python3 -I test-data/test_gbif.py` (no network, no pytest): requests is
mocked, the shared store is redirected to a temp dir, and the canned responses are the live
shapes (verified 2026-12-02 against api.gbif.org/v1):

  /occurrence/search          -> {offset, limit, endOfRecords, count, results[]}
  /occurrence/count           -> a bare integer body
  /species/match              -> {usageKey, scientificName, rank, matchType, confidence}
  POST /occurrence/download/request -> the download key as plain text
  /occurrence/download/{key}  -> {key, status, doi, downloadLink, totalRecords, request{...}}
  downloadLink                -> a zip (PK magic)

Credentials come only from GBIF_USER/GBIF_PASSWORD/GBIF_EMAIL; the suite asserts they never
appear in the manifest, the store or an exception message.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import occurrence_gbif as g  # noqa: E402

KEY = "0001005-130906152512535"
DOI = "10.15468/dl.kn7431"
USER, PASSWORD, EMAIL = "gbif_tester", "s3cr3t-Pa55word", "tester@example.org"
ZIP_BYTES = b"PK\x03\x04" + b"\x00" * 60 + b"PK\x05\x06" + b"\x00" * 18


def search_page(n=1, count=None, end=True, offset=0, limit=300):
    results = [{"key": offset + i, "scientificName": "Chelonia mydas",
                "license": "http://creativecommons.org/publicdomain/zero/1.0/legalcode",
                "country": "AU", "year": 2015} for i in range(n)]
    return {"offset": offset, "limit": limit, "endOfRecords": end,
            "count": count if count is not None else n, "results": results}


STATUS_READY = {
    "key": KEY, "status": "SUCCEEDED", "doi": DOI,
    "downloadLink": f"https://api.gbif.org/v1/occurrence/download/request/{KEY}.zip",
    "totalRecords": 42, "size": len(ZIP_BYTES), "created": "2026-12-02T00:00:00.000+00:00",
    "license": "http://creativecommons.org/licenses/by-nc/4.0/legalcode",
    "request": {"format": "SIMPLE_CSV",
                "predicate": {"type": "equals", "key": "TAXON_KEY", "value": "2442225"}},
}


class FakeResp:
    def __init__(self, body=b"", status=200, ctype="application/json", headers=None):
        self.status_code = status
        self.content = body.encode("utf-8") if isinstance(body, str) else body
        self.text = self.content.decode("utf-8", "replace")
        self.headers = {"Content-Type": ctype, **(headers or {})}

    def json(self):
        return json.loads(self.text)

    def iter_content(self, size=1 << 20):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]


class FakeSession:
    """Dispatch on (method, url); records every call. `handler` returns a FakeResp."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None, stream=False,
            allow_redirects=True):
        self.calls.append(("GET", url, dict(params or {}), bool(stream)))
        return self.handler("GET", url, dict(params or {}))

    def post(self, url, json=None, auth=None, headers=None, timeout=None):
        self.calls.append(("POST", url, json, auth))
        return self.handler("POST", url, json)


class NoRateLimiter:
    def __init__(self, *a, **k):
        pass

    def wait(self):
        pass


def make_args(**over):
    base = dict(scientific_name=None, taxon_key=None, dataset_key=None, country=None,
                year=None, wkt=None, basis_of_record=None, limit=300, offset=0,
                refresh=False, outdir=None, i_accept_license=False, format="simple_csv",
                timeout=3600.0, description="test download", key=None, email="",
                api_key="")
    base.update(over)
    return argparse.Namespace(**base)


def read_manifest(path):
    with open(path, encoding="utf-8") as fh:
        lines = [line.rstrip("\n").split("\t") for line in fh if line.strip()]
    return lines[0], [dict(zip(lines[0], row)) for row in lines[1:]]


def all_text(*roots):
    """Every byte of every file under the given roots, for credential-leak assertions."""
    out = []
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                with open(os.path.join(dirpath, name), "rb") as fh:
                    out.append(fh.read().decode("utf-8", "replace"))
    return "\n".join(out)


class GbifTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gbif-")
        self.out = os.path.join(self.tmp, "out")
        self.store = os.path.join(self.tmp, "store")
        self._env = mock.patch.dict(os.environ, {"BIODB_FETCH_STORE": self.store},
                                    clear=False)
        self._env.start()
        for name in g.CRED_VARS:
            os.environ.pop(name, None)
        self._rate = mock.patch.object(g, "RateLimiter", NoRateLimiter)
        self._rate.start()
        self.sleeps = []
        self._sleep = mock.patch.object(g.time, "sleep", side_effect=self.sleeps.append)
        self._sleep.start()

    def tearDown(self):
        self._sleep.stop()
        self._rate.stop()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install(self, handler):
        session = FakeSession(handler)
        patcher = mock.patch.object(g.requests, "Session", return_value=session)
        patcher.start()
        self.addCleanup(patcher.stop)
        return session


class SearchTest(GbifTestBase):
    def test_cache_miss_then_hit_with_manifest_fields(self):
        session = self.install(lambda m, u, p: FakeResp(json.dumps(search_page(3, count=3))))

        dest, extra = g.gbif_search(make_args(scientific_name="Chelonia mydas", limit=3))
        self.assertEqual(extra["cache"], "miss")
        self.assertEqual(extra["records"], 3)
        self.assertEqual(extra["count"], 3)
        self.assertTrue(os.path.exists(dest))
        self.assertTrue(os.path.exists(dest + ".sha256"))
        with open(dest, encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh]
        self.assertEqual(len(lines), 3)
        for rec in lines:
            self.assertIn("license", rec)
        # one page, size == limit, offset 0, and never above the documented 300-record page
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][2]["limit"], 3)
        self.assertEqual(session.calls[0][2]["offset"], 0)
        self.assertEqual(session.calls[0][2]["scientificName"], "Chelonia mydas")

        row = {"accession": "gbif_occurrence:Chelonia mydas", "source": "gbif-occurrence-search",
               "url": extra["url"], "path": dest, "tool": g.TOOL, "format": "jsonl",
               "cache": extra["cache"]}
        mpath = g.manifest_append(self.out, [row], g.TOOL)
        header, entries = read_manifest(mpath)
        self.assertEqual(header, ["accession", "source", "url", "path", "md5", "bytes",
                                  "retrieval_date", "tool", "format", "contract_version",
                                  "cache"])
        self.assertEqual(entries[0]["contract_version"], "2")
        with open(dest, "rb") as fh:
            self.assertEqual(entries[0]["md5"], hashlib.md5(fh.read()).hexdigest())
        self.assertEqual(entries[0]["cache"], "miss")

        # second call: store hit, zero network
        before = len(session.calls)
        dest2, extra2 = g.gbif_search(make_args(scientific_name="Chelonia mydas", limit=3))
        self.assertEqual(extra2["cache"], "hit")
        self.assertEqual(dest2, dest)
        self.assertEqual(extra2["records"], 3)
        self.assertEqual(len(session.calls), before)

    def test_pages_in_300_record_chunks(self):
        def handler(method, url, params):
            offset, size = params["offset"], params["limit"]
            n = min(size, max(0, 700 - offset))
            return FakeResp(json.dumps(search_page(n, count=700, end=offset + size >= 700,
                                                   offset=offset, limit=size)))

        session = self.install(handler)
        dest, extra = g.gbif_search(make_args(taxon_key=3855, limit=700))
        self.assertEqual(extra["records"], 700)
        self.assertEqual(extra["pages"], 3)
        sizes = [(c[2]["offset"], c[2]["limit"]) for c in session.calls]
        self.assertEqual(sizes, [(0, 300), (300, 300), (600, 100)])
        with open(dest, encoding="utf-8") as fh:
            self.assertEqual(sum(1 for _ in fh), 700)

    def test_empty_result_fails_loudly(self):
        self.install(lambda m, u, p: FakeResp(json.dumps({"count": 0, "results": [],
                                                          "endOfRecords": True})))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_search(make_args(scientific_name="Nope nope", limit=5))
        self.assertIn("no records", str(ctx.exception))

    def test_html_response_fails_loudly(self):
        self.install(lambda m, u, p: FakeResp("<html><body>oops</body></html>",
                                              ctype="text/html"))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_search(make_args(taxon_key=3855, limit=5))
        self.assertIn("HTML", str(ctx.exception))

    def test_deep_paging_and_hard_cap_refused_before_network(self):
        session = self.install(lambda m, u, p: FakeResp(json.dumps(search_page(1))))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_search(make_args(taxon_key=3855, limit=300, offset=99_999))
        msg = str(ctx.exception)
        self.assertIn("deep paging", msg)
        self.assertIn("100000", msg)
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_search(make_args(taxon_key=3855, limit=10_001))
        self.assertIn("cap", str(ctx.exception))
        self.assertEqual(session.calls, [])

    def test_429_honours_retry_after_then_succeeds(self):
        state = {"n": 0}

        def handler(method, url, params):
            state["n"] += 1
            if state["n"] == 1:
                return FakeResp("slow down", status=429, ctype="text/plain",
                                headers={"Retry-After": "7"})
            return FakeResp(json.dumps(search_page(1)))

        self.install(handler)
        dest, extra = g.gbif_search(make_args(taxon_key=3855, limit=1))
        self.assertEqual(extra["cache"], "miss")
        self.assertIn(7.0, self.sleeps)

    def test_429_exhausts_bounded_retries(self):
        self.install(lambda m, u, p: FakeResp("rate limited", status=429, ctype="text/plain",
                                              headers={"Retry-After": "1"}))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_search(make_args(taxon_key=3855, limit=1))
        self.assertIn("429", str(ctx.exception))
        self.assertIn("attempts", str(ctx.exception))


class CountTest(GbifTestBase):
    def test_count_resolves_name_then_hits_count_endpoint(self):
        def handler(method, url, params):
            if url.endswith("/species/match"):
                return FakeResp(json.dumps({"usageKey": 2442225, "scientificName": "Chelonia mydas",
                                            "rank": "SPECIES", "matchType": "EXACT",
                                            "confidence": 99}))
            if url.endswith("/occurrence/count"):
                return FakeResp("137027")
            raise AssertionError(f"unexpected URL: {url}")

        session = self.install(handler)
        total, extra = g.gbif_count(make_args(scientific_name="Chelonia mydas", country="AU",
                                              year="2015,2020",
                                              basis_of_record="PRESERVED_SPECIMEN"))
        self.assertEqual(total, 137027)
        self.assertEqual(extra["endpoint"], "count")
        self.assertEqual(extra["resolved"]["key"], 2442225)
        count_params = session.calls[1][2]
        self.assertEqual(count_params["taxonKey"], 2442225)
        self.assertEqual(count_params["country"], "AU")
        self.assertEqual(count_params["year"], "2015,2020")
        self.assertEqual(count_params["basisOfRecord"], "PRESERVED_SPECIMEN")
        self.assertNotIn("scientificName", count_params)  # rejected by /occurrence/count

    def test_count_with_wkt_falls_back_to_search_count(self):
        def handler(method, url, params):
            self.assertTrue(url.endswith("/occurrence/search"))
            self.assertEqual(params["limit"], 0)
            self.assertIn("geometry", params)
            return FakeResp(json.dumps({"count": 211, "results": [], "endOfRecords": True}))

        self.install(handler)
        total, extra = g.gbif_count(make_args(taxon_key=3855, wkt="POLYGON((0 0,1 0,1 1,0 0))"))
        self.assertEqual(total, 211)
        self.assertEqual(extra["endpoint"], "search")

    def test_count_sums_one_call_per_country(self):
        def handler(method, url, params):
            self.assertTrue(url.endswith("/occurrence/count"))
            return FakeResp({"AU": "100", "NZ": "23"}[params["country"]])

        session = self.install(handler)
        total, extra = g.gbif_count(make_args(taxon_key=3855, country="AU,NZ"))
        self.assertEqual(total, 123)  # OR semantics, summed per country (repeated params are ignored)
        self.assertEqual(extra["per_country"], {"AU": 100, "NZ": 23})
        self.assertEqual([c[2]["country"] for c in session.calls], ["AU", "NZ"])

    def test_count_non_integer_body_fails_loudly(self):
        self.install(lambda m, u, p: FakeResp("Invalid parameter name: scientificName",
                                              ctype="text/plain"))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_count(make_args(taxon_key=3855))
        self.assertIn("non-integer", str(ctx.exception))


class DownloadTest(GbifTestBase):
    def enable_creds(self):
        os.environ.update({"GBIF_USER": USER, "GBIF_PASSWORD": PASSWORD, "GBIF_EMAIL": EMAIL})

    def full_handler(self, statuses=None, post=None):
        statuses = list(statuses or [STATUS_READY])

        def handler(method, url, params):
            if method == "GET" and url.endswith("/species/match"):
                return FakeResp(json.dumps({"usageKey": 2442225, "matchType": "EXACT",
                                            "scientificName": "Chelonia mydas"}))
            if method == "POST" and url.endswith("/occurrence/download/request"):
                return post or FakeResp(KEY, ctype="text/plain")
            if method == "GET" and "/occurrence/download/" in url and not url.endswith(".zip"):
                return FakeResp(json.dumps(statuses.pop(0) if len(statuses) > 1 else statuses[0]))
            if url.endswith(".zip"):
                return FakeResp(ZIP_BYTES, ctype="application/zip")
            raise AssertionError(f"unexpected URL: {url}")

        return handler

    def test_missing_env_vars_fail_before_any_network_call(self):
        def handler(method, url, params):
            raise AssertionError(f"network call attempted before the credential gate: {url}")

        session = self.install(handler)
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_download(make_args(scientific_name="Chelonia mydas", i_accept_license=True))
        msg = str(ctx.exception)
        for name in g.CRED_VARS:
            self.assertIn(name, msg)
        self.assertIn("environment", msg)
        self.assertEqual(session.calls, [])
        self.assertFalse(os.path.exists(os.path.join(self.store, "occurrence-gbif")))

    def test_license_gate_blocks_download(self):
        self.enable_creds()
        session = self.install(lambda m, u, p: FakeResp(json.dumps(STATUS_READY)))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_download(make_args(taxon_key=2442225, i_accept_license=False))
        self.assertIn("--i-accept-license", str(ctx.exception))
        self.assertEqual(session.calls, [])

    def test_download_polls_then_fetches_zip_and_records_key_and_doi(self):
        self.enable_creds()
        preparing = dict(STATUS_READY, status="PREPARING", downloadLink=None, doi=None,
                         totalRecords=None)
        session = self.install(self.full_handler([preparing, STATUS_READY]))

        dest, extra = g.gbif_download(make_args(taxon_key=2442225, i_accept_license=True))
        self.assertEqual(extra["cache"], "miss")
        self.assertEqual(extra["key"], KEY)
        self.assertEqual(extra["doi"], DOI)
        self.assertTrue(os.path.exists(dest))
        with zipfile.ZipFile(dest) as zf:  # the store file really is a zip
            self.assertEqual(zf.namelist(), [])

        post = [c for c in session.calls if c[0] == "POST"][0]
        self.assertEqual(post[2]["format"], "SIMPLE_CSV")
        self.assertEqual(post[2]["predicate"]["key"], "TAXON_KEY")
        self.assertEqual(post[2]["predicate"]["value"], "2442225")
        self.assertEqual(post[3], (USER, PASSWORD))
        polls = [c for c in session.calls if c[0] == "GET" and "/occurrence/download/" in c[1]
                 and not c[1].endswith(".zip")]
        self.assertEqual([c[2] for c in polls], [{}, {}])  # PREPARING, then SUCCEEDED

        meta = json.loads(open(dest + ".meta.json", encoding="utf-8").read())
        self.assertEqual(meta["key"], KEY)
        self.assertEqual(meta["doi"], DOI)
        self.assertEqual(meta["totalRecords"], 42)

        row = g._download_row(dest, extra, extra["cache"])
        self.assertEqual(row["accession"], f"gbif_download_{KEY}")
        self.assertEqual(row["url"], f"https://doi.org/{DOI}")
        self.assertEqual(row["source"], "gbif-occurrence-download")
        self.assertIn(KEY, row["tool"])
        self.assertIn(DOI, row["tool"])
        self.assertIn("total-records=42", row["tool"])
        mpath = g.manifest_append(self.out, [row], row["tool"])
        header, entries = read_manifest(mpath)
        self.assertEqual(entries[0]["contract_version"], "2")
        self.assertEqual(entries[0]["cache"], "miss")
        self.assertEqual(entries[0]["md5"], hashlib.md5(ZIP_BYTES).hexdigest())

    def test_cache_hit_skips_resubmission(self):
        self.enable_creds()
        session = self.install(self.full_handler())
        args = make_args(taxon_key=2442225, i_accept_license=True)
        dest, first = g.gbif_download(args)
        self.assertEqual(first["cache"], "miss")
        before = len(session.calls)
        dest2, second = g.gbif_download(make_args(taxon_key=2442225, i_accept_license=True))
        self.assertEqual(second["cache"], "hit")
        self.assertEqual(dest2, dest)
        self.assertEqual(second["key"], KEY)
        self.assertEqual(second["doi"], DOI)
        self.assertEqual(len(session.calls), before)  # no match probe, no POST, no poll

    def test_timeout_prints_the_key_for_resume(self):
        self.enable_creds()
        pending = dict(STATUS_READY, status="PREPARING", downloadLink=None, doi=None)
        self.install(self.full_handler([pending]))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_download(make_args(taxon_key=2442225, i_accept_license=True, timeout=0))
        msg = str(ctx.exception)
        self.assertIn(KEY, msg)
        self.assertIn("resume", msg)

    def test_failed_status_fails_loudly(self):
        self.enable_creds()
        failed = dict(STATUS_READY, status="KILLED", error="user killed the download")
        self.install(self.full_handler([failed]))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_download(make_args(taxon_key=2442225, i_accept_license=True))
        self.assertIn("KILLED", str(ctx.exception))
        self.assertIn("killed the download", str(ctx.exception))

    def test_cancelled_status_fails_loudly(self):
        self.enable_creds()
        cancelled = dict(STATUS_READY, status="CANCELLED", error="cancelled by user")
        self.install(self.full_handler([cancelled]))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_download(make_args(taxon_key=2442225, i_accept_license=True))
        self.assertIn("CANCELLED", str(ctx.exception))

    def test_403_never_echoes_credentials(self):
        self.enable_creds()
        self.install(self.full_handler(post=FakeResp("Access is denied", status=403,
                                                     ctype="text/plain")))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_download(make_args(taxon_key=2442225, i_accept_license=True))
        msg = str(ctx.exception)
        self.assertIn("403", msg)
        self.assertNotIn(PASSWORD, msg)
        self.assertNotIn(USER, msg)
        self.assertNotIn(EMAIL, msg)

    def test_credentials_absent_from_store_manifest_and_meta(self):
        self.enable_creds()
        self.install(self.full_handler())
        args = make_args(taxon_key=2442225, i_accept_license=True)
        dest, extra = g.gbif_download(args)
        row = g._download_row(dest, extra, extra["cache"])
        g.manifest_append(self.out, [row], row["tool"])
        text = all_text(self.store, self.out)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn(USER, text)
        self.assertNotIn(EMAIL, text)
        self.assertIn(KEY, text)

    def test_non_zip_payload_fails_loudly(self):
        self.enable_creds()

        def handler(method, url, params):
            if method == "POST":
                return FakeResp(KEY, ctype="text/plain")
            if url.endswith(".zip"):
                return FakeResp("<html>expired</html>", ctype="text/html")
            return FakeResp(json.dumps(STATUS_READY))

        self.install(handler)
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_download(make_args(taxon_key=2442225, i_accept_license=True))
        self.assertIn("HTML", str(ctx.exception))


class ResumeTest(GbifTestBase):
    def test_resume_polls_and_fetches_without_submitting(self):
        def handler(method, url, params):
            self.assertEqual(method, "GET")  # never re-submits
            if url.endswith(".zip"):
                return FakeResp(ZIP_BYTES, ctype="application/zip")
            return FakeResp(json.dumps(STATUS_READY))

        self.install(handler)  # no credentials in the env at all
        dest, extra = g.gbif_resume(make_args(key=KEY))
        self.assertEqual(extra["cache"], "miss")
        self.assertEqual(extra["key"], KEY)
        row = g._download_row(dest, extra, extra["cache"])
        self.assertEqual(row["accession"], f"gbif_download_{KEY}")
        self.assertEqual(row["url"], f"https://doi.org/{DOI}")

    def test_resume_rejects_a_malformed_key(self):
        session = self.install(lambda m, u, p: FakeResp(json.dumps(STATUS_READY)))
        with self.assertRaises(SystemExit) as ctx:
            g.gbif_resume(make_args(key="not-a-key"))
        self.assertIn("not a GBIF download key", str(ctx.exception))
        self.assertEqual(session.calls, [])


class CliTest(GbifTestBase):
    def test_common_flags_work_before_and_after_the_subcommand(self):
        calls = []

        def handler(method, url, params):
            calls.append(params)
            return FakeResp(json.dumps(search_page(1)))

        self.install(handler)
        # --outdir BEFORE the subcommand
        self.assertEqual(g.main(["--outdir", self.out, "search", "--taxon-key", "3855",
                                 "--limit", "1"]), 0)
        self.assertTrue(os.path.exists(os.path.join(self.out, "manifest.tsv")))
        # --outdir AFTER the subcommand (limit=2 -> a different store identity, so a fresh fetch)
        other = os.path.join(self.tmp, "out2")
        self.assertEqual(g.main(["search", "--taxon-key", "3855", "--limit", "2",
                                 "--outdir", other]), 0)
        self.assertTrue(os.path.exists(os.path.join(other, "manifest.tsv")))
        self.assertEqual(len(calls), 2)

    def test_count_cli_accepts_refresh_after_subcommand(self):
        self.install(lambda m, u, p: FakeResp("5"))
        self.assertEqual(g.main(["count", "--taxon-key", "3855", "--refresh",
                                 "--outdir", self.out]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
