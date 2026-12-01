#!/usr/bin/env python3
"""Offline test for the BOLD v5 path in scripts/marker_refs.py.

Runs with plain `python3 -I test-data/test_bold_v5.py` (no network, no pytest):
requests is mocked, the shared store is redirected to a temp dir, and the
canned responses are the shapes the live portal returns:

  /api/query/preprocessor -> {"successful_terms": [{"submitted": ..., "matched": ...}]}
  /api/summary?fields=marker_code -> {"marker_code": {"COI-5P": 3}}
  /api/query?extent=full -> {"query_id": ..., "extent_limit": null}
  /api/documents/<id>/download?format=tsv -> BCDM TSV (processid, marker_code, nuc, ...)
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
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import marker_refs as mr  # noqa: E402

TSV = (
    "processid\tmarker_code\tnuc\n"
    "ACHI033-18\tCOI-5P\tACGTACGT\n"
    "ACHI034-18\tCOI-5P\tTTTTGGGG\n"
)


class FakeResp:
    """Minimal stand-in for requests.Response (status, headers, text, json, iter_content)."""

    def __init__(self, body="", status=200, ctype="application/json"):
        self.status_code = status
        self.text = body
        self.content = body.encode("utf-8")
        self.headers = {"Content-Type": ctype}
        self.url = "https://portal.boldsystems.org/api"

    def json(self):
        return json.loads(self.text)

    def iter_content(self, size=1 << 20):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]


class FakeSession:
    """Routes the three JSON calls + the TSV download; records every call."""

    def __init__(self, preprocessor=None, summary=None, query=None, download=None):
        self.calls = []
        self.preprocessor = preprocessor or FakeResp(json.dumps(
            {"successful_terms": [{"submitted": "tax:na:Thunnus", "matched": "tax:genus:Thunnus"}]}))
        self.summary = summary or FakeResp(json.dumps({"marker_code": {"COI-5P": 3}}))
        self.query = query or FakeResp(json.dumps({"query_id": "QIDTEST==", "extent_limit": None}))
        self.download = download or FakeResp(TSV, ctype="text/tab-separated-values; charset=utf-8")

    def get(self, url, headers=None, params=None, timeout=None, stream=False):
        self.calls.append((url, dict(params or {}), bool(stream)))
        if url.endswith("/api/query/preprocessor"):
            return self.preprocessor
        if url.endswith("/api/summary"):
            return self.summary
        if url.endswith("/api/query"):
            return self.query
        if "/api/documents/" in url and url.endswith("/download"):
            return self.download
        raise AssertionError(f"unexpected URL: {url}")


class NoRateLimiter:
    def __init__(self, *a, **k):
        pass

    def wait(self):
        pass


def make_args(**over):
    base = dict(taxon="Thunnus", i_accept_license=True, refresh=False)
    base.update(over)
    return argparse.Namespace(**base)


def read_manifest(path):
    with open(path, encoding="utf-8") as fh:
        lines = [line.rstrip("\n").split("\t") for line in fh if line.strip()]
    return lines[0], [dict(zip(lines[0], row)) for row in lines[1:]]


class BoldV5Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bold-v5-")
        self.out = os.path.join(self.tmp, "out")
        self.store = os.path.join(self.tmp, "store")
        self._env = mock.patch.dict(os.environ, {"BIODB_FETCH_STORE": self.store})
        self._env.start()
        self._rate = mock.patch.object(mr, "RateLimiter", NoRateLimiter)
        self._rate.start()

    def tearDown(self):
        self._rate.stop()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, session, **over):
        with mock.patch.object(mr.requests, "Session", return_value=session):
            return mr.bold(make_args(**over), self.out)

    def test_cache_miss_then_hit_with_manifest_fields(self):
        session = FakeSession()
        rows = self._run(session)
        row = rows[0]
        self.assertEqual(row["cache"], "miss")
        self.assertEqual(row["source"], "bold-api")
        self.assertEqual(row["format"], "tsv")
        self.assertTrue(os.path.exists(row["path"]))
        with open(row["path"], encoding="utf-8") as fh:
            self.assertEqual(fh.read(), TSV)
        self.assertTrue(os.path.exists(row["path"] + ".sha256"))
        # v5 flow: preprocessor -> summary -> query -> download(tsv)
        paths = [url.rsplit("/api/", 1)[-1] for url, _, _ in session.calls]
        self.assertEqual(paths[:3], ["query/preprocessor", "summary", "query"])
        self.assertIn("documents/QIDTEST==/download", paths[3])
        self.assertEqual(session.calls[3][1], {"format": "tsv"})

        mpath = mr.manifest_append(self.out, rows, mr.TOOL)
        header, entries = read_manifest(mpath)
        self.assertEqual(header[-2:], ["contract_version", "cache"])
        miss = [e for e in entries if e["cache"] == "miss"]
        self.assertEqual(len(miss), 1)
        self.assertEqual(miss[0]["contract_version"], "2")
        self.assertEqual(miss[0]["md5"], hashlib.md5(TSV.encode()).hexdigest())
        self.assertEqual(miss[0]["bytes"], str(len(TSV.encode())))
        self.assertEqual(miss[0]["accession"], "Thunnus")

        # second call: served from the store, no network at all
        second = FakeSession()
        hit_rows = self._run(second)
        self.assertEqual(hit_rows[0]["cache"], "hit")
        self.assertEqual(hit_rows[0]["path"], row["path"])
        self.assertEqual(second.calls, [])

        mr.manifest_append(self.out, hit_rows, mr.TOOL)
        _, entries = read_manifest(mpath)
        self.assertEqual([e["cache"] for e in entries], ["miss", "hit"])
        self.assertEqual({e["md5"] for e in entries}, {hashlib.md5(TSV.encode()).hexdigest()})

    def test_html_404_fails_loudly(self):
        session = FakeSession(preprocessor=FakeResp("<html><body>404</body></html>", status=404,
                                                    ctype="text/html"))
        with self.assertRaises(SystemExit) as ctx:
            self._run(session)
        msg = str(ctx.exception)
        self.assertIn("404", msg)
        self.assertIn("HTML", msg)
        self.assertIn("found dead on 2026-12-02", msg)
        self.assertFalse(os.path.exists(os.path.join(self.store, "marker-references")))

    def test_html_download_fails_loudly(self):
        session = FakeSession(download=FakeResp("<!DOCTYPE html><html>nope</html>",
                                                ctype="text/html; charset=UTF-8"))
        with self.assertRaises(SystemExit) as ctx:
            self._run(session)
        self.assertIn("HTML", str(ctx.exception))

    def test_empty_result_fails_loudly(self):
        session = FakeSession(summary=FakeResp(json.dumps({"marker_code": {}})))
        with self.assertRaises(SystemExit) as ctx:
            self._run(session)
        self.assertIn("0 records", str(ctx.exception))

    def test_header_only_download_fails_loudly(self):
        session = FakeSession(download=FakeResp("processid\tmarker_code\tnuc\n",
                                                ctype="text/tab-separated-values"))
        with self.assertRaises(SystemExit) as ctx:
            self._run(session)
        self.assertIn("no records", str(ctx.exception))

    def test_explicit_triplets_pass_through(self):
        session = FakeSession()
        self._run(session, taxon="tax:species:Thunnus thynnus")
        pre_params = session.calls[0][1]
        self.assertEqual(pre_params["query"], "tax:species:Thunnus thynnus")
        self.assertEqual(session.calls[0][2], False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
