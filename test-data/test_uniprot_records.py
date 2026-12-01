#!/usr/bin/env python3
"""Offline test for the UniProtKB record subcommands in scripts/idmap.py.

Runs with plain `python3 -I test-data/test_uniprot_records.py` — no network, no pytest:
requests is mocked, the shared store is redirected to a temp dir, and the canned bodies are
the shapes rest.uniprot.org returned on 2026-12-02 (release 2026_04):

  HEAD /uniprotkb/search?query=reviewed:true&size=1
       x-uniprot-release: 2026_04, x-uniprot-release-date: 04-November-2026
  GET  /uniprotkb/accessions?accessions=...&format=fasta|tsv
       x-total-results: <number of accessions supplied>, x-uniprot-release, content-length
  GET  /uniprotkb/stream?query=...&format=fasta
       x-uniprot-release (the stream endpoint sends no x-total-results)
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import idmap as im  # noqa: E402

RELEASE = "2026_04"
RELEASE_DATE = "04-November-2026"

FASTA = (
    ">sp|P69905|HBA_HUMAN Hemoglobin subunit alpha OS=Homo sapiens OX=9606 GN=HBA1 PE=1 SV=2\n"
    "MVLSPADKTNVKAAWGKVGAHAGEYGAEALERMFLSFPTTKTYFPHFDLSHGSAQVKGHG\n"
    ">sp|P0DPR3|TRDD1_HUMAN T cell receptor delta diversity 1 OS=Homo sapiens OX=9606\n"
    "EI\n"
).encode()

TSV = (
    "Entry\tEntry Name\tProtein names\n"
    "P0DPR3\tTRDD1_HUMAN\tT cell receptor delta diversity 1\n"
    "P69905\tHBA_HUMAN\tHemoglobin subunit alpha\n"
).encode()


class FakeResp:
    """Minimal requests.Response stand-in (status, headers, content, iter_content)."""

    def __init__(self, body=b"", status=200, ctype="text/plain;format=fasta",
                 headers=None, drop_headers=()):
        self.status_code = status
        self.content = body
        self.text = body.decode("utf-8", "replace")
        self.headers = {"Content-Type": ctype}
        self.headers.update(headers or {})
        for name in drop_headers:
            self.headers.pop(name, None)

    def iter_content(self, size=1 << 16):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]


def up_headers(total=None, release=RELEASE, release_date=RELEASE_DATE, length=None):
    """Response headers in the shapes the live API sends (mixed-case on purpose)."""
    headers = {"x-uniprot-release": release}
    if release_date:
        headers["x-uniprot-release-date"] = release_date
    if total is not None:
        headers["X-Total-Results"] = str(total)
    if length is not None:
        headers["Content-Length"] = str(length)
    return headers


class FakeUniProt:
    """HEAD probe + a queue of GET responses; records every call for assertions."""

    def __init__(self, get_responses=(), release=RELEASE, release_date=RELEASE_DATE,
                 head_status=200, head_headers=None):
        self.queue = list(get_responses)
        self.release = release
        self.release_date = release_date
        self.head_status = head_status
        self.head_headers = head_headers
        self.heads = []
        self.gets = []

    def head(self, url, params=None, headers=None, timeout=None):
        self.heads.append({"url": url, "params": params, "headers": headers})
        if self.head_headers is not None:
            hdrs = dict(self.head_headers)
        else:
            hdrs = up_headers(release=self.release, release_date=self.release_date)
        if self.head_status != 200:
            hdrs = {}
        return FakeResp(status=self.head_status, ctype="application/json", headers=hdrs)

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        self.gets.append({"url": url, "params": dict(params or {}), "stream": stream,
                          "headers": headers})
        if not self.queue:
            raise AssertionError(f"unexpected GET: {url} {params}")
        return self.queue.pop(0)


class NoRateLimiter:
    def __init__(self, *a, **k):
        pass

    def wait(self):
        pass


def read_manifest(path):
    with open(path, encoding="utf-8") as fh:
        lines = [line.rstrip("\n").split("\t") for line in fh if line.strip()]
    return lines[0], [dict(zip(lines[0], row)) for row in lines[1:]]


class UniprotRecordsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="uniprot-")
        self.out = os.path.join(self.tmp, "out")
        self.store = os.path.join(self.tmp, "store")
        self._env = mock.patch.dict(os.environ, {"BIODB_FETCH_STORE": self.store})
        self._env.start()
        self._rate = mock.patch.object(im, "RateLimiter", NoRateLimiter)
        self._rate.start()
        self.ids_file = os.path.join(self.tmp, "ids.txt")
        with open(self.ids_file, "w", encoding="utf-8") as fh:
            fh.write("# a comment line is ignored\nP69905\nP0DPR3\n")

    def tearDown(self):
        self._rate.stop()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_main(self, argv, fake):
        """Run idmap.main with the fake transport; return (stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        argv = argv + ["--outdir", self.out]
        with mock.patch.object(im.requests, "head", fake.head), \
                mock.patch.object(im.requests, "get", fake.get), \
                redirect_stdout(out), redirect_stderr(err):
            im.main(argv)
        return out.getvalue(), err.getvalue()

    def store_payloads(self):
        root = os.path.join(self.store, "uniprot-records")
        if not os.path.isdir(root):
            return []
        return sorted(f for f in os.listdir(root) if not f.endswith((".sha256", ".part")))

    # ----------------------------------------------------------- happy path
    def test_fetch_records_cache_miss_then_hit_with_md5(self):
        fake = FakeUniProt([FakeResp(FASTA, headers=up_headers(total=2, length=len(FASTA)))])
        self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)

        calls = fake.gets
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["url"].endswith("/uniprotkb/accessions"))
        self.assertEqual(calls[0]["params"]["accessions"], "P0DPR3,P69905")  # sorted, deduped
        self.assertEqual(calls[0]["params"]["format"], "fasta")
        self.assertTrue(calls[0]["stream"], "the accessions payload must be streamed")
        self.assertEqual(calls[0]["headers"]["Accept-Encoding"], "identity",
                         "identity encoding keeps Content-Length byte-exact")
        self.assertEqual(fake.heads[0]["url"], f"{im.UNIPROT}/uniprotkb/search")

        cols, rows = read_manifest(os.path.join(self.out, "manifest.tsv"))
        self.assertEqual(cols, ["accession", "source", "url", "path", "md5", "bytes",
                                "retrieval_date", "tool", "format", "contract_version", "cache"])
        first = rows[-1]
        self.assertEqual(first["source"], "uniprotkb-accessions")
        self.assertEqual(first["format"], "fasta")
        self.assertEqual(first["contract_version"], "2")
        self.assertEqual(first["cache"], "miss")
        self.assertIn(f"uniprot-release={RELEASE}", first["tool"])
        self.assertIn(RELEASE_DATE, first["tool"])
        payload = first["path"]
        self.assertTrue(payload.startswith(os.path.join(self.store, "uniprot-records")))
        with open(payload, "rb") as fh:
            body = fh.read()
        self.assertEqual(body, FASTA)
        self.assertEqual(first["md5"], hashlib.md5(body).hexdigest())
        self.assertEqual(first["bytes"], str(len(FASTA)))
        self.assertEqual(len(self.store_payloads()), 1, "one store file per request identity")

        # same request again -> cache hit, no payload GET, same path, fresh md5
        fake2 = FakeUniProt([])
        self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake2)
        self.assertEqual(fake2.gets, [], "a cache hit must not re-download")
        self.assertEqual(len(fake2.heads), 1, "the release probe still runs (identity is scoped)")
        _, rows2 = read_manifest(os.path.join(self.out, "manifest.tsv"))
        hit = rows2[-1]
        self.assertEqual(hit["cache"], "hit")
        self.assertEqual(hit["path"], payload)
        self.assertEqual(hit["md5"], first["md5"])
        self.assertEqual(hit["contract_version"], "2")

    def test_identity_is_release_scoped(self):
        self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"],
                      FakeUniProt([FakeResp(FASTA, headers=up_headers(total=2, length=len(FASTA)))]))
        _, rows = read_manifest(os.path.join(self.out, "manifest.tsv"))
        first_path = rows[-1]["path"]
        self.assertIn(f"release={RELEASE}", rows[-1]["tool"])

        # a new UniProt release is a different identity -> cache miss, new store file
        fake = FakeUniProt([FakeResp(FASTA, headers=up_headers(
            total=2, release="2026_05", release_date="20-November-2026"))],
            release="2026_05", release_date="20-November-2026")
        self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)
        self.assertEqual(len(fake.gets), 1, "a new release must not be served from the old cache")
        _, rows = read_manifest(os.path.join(self.out, "manifest.tsv"))
        second = rows[-1]
        self.assertEqual(second["cache"], "miss")
        self.assertNotEqual(second["path"], first_path)
        self.assertIn("uniprot-release=2026_05", second["tool"])
        self.assertEqual(len(self.store_payloads()), 2)

    def test_tsv_chunks_merge_into_one_file_with_one_header(self):
        ids = [f"P{i:05d}" for i in range(1, 601)]  # 600 ids -> >4000 encoded chars -> 2 chunks
        with open(self.ids_file, "w", encoding="utf-8") as fh:
            fh.write("\n".join(ids) + "\n")
        chunks = im.chunk_ids(sorted(set(ids)))
        self.assertEqual(len(chunks), 2, "encoded accessions= must stay under the URL budget")
        self.assertTrue(all(len(c) <= im.CHUNK_MAX_ACCESSIONS for c in chunks))

        responses = []
        for chunk in chunks:
            body = ("Entry\tProtein names\n" + "".join(f"{a}\tprotein {a}\n" for a in chunk)).encode()
            responses.append(FakeResp(body, ctype="text/plain;format=tsv",
                                      headers=up_headers(total=len(chunk), length=len(body))))
        fake = FakeUniProt(responses)
        self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "tsv",
                       "--fields", "accession,protein_name"], fake)
        self.assertEqual(len(fake.gets), 2)
        self.assertEqual(fake.gets[0]["params"]["fields"], "accession,protein_name")
        _, rows = read_manifest(os.path.join(self.out, "manifest.tsv"))
        with open(rows[-1]["path"], encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "Entry\tProtein names")
        self.assertEqual(sum(1 for ln in lines if ln == "Entry\tProtein names"), 1)
        self.assertEqual(len(lines), 601)

    def test_search_limit_stops_the_stream(self):
        fake = FakeUniProt([FakeResp(FASTA, headers=up_headers())])
        self.run_main(["uniprot-search", "--query", "gene:HBA1 AND reviewed:true",
                       "--format", "fasta", "--limit", "1"], fake)
        call = fake.gets[0]
        self.assertTrue(call["url"].endswith("/uniprotkb/stream"))
        self.assertEqual(call["params"]["query"], "gene:HBA1 AND reviewed:true")
        self.assertNotIn("size", call["params"], "stream ignores `size`; --limit stops the read")
        _, rows = read_manifest(os.path.join(self.out, "manifest.tsv"))
        with open(rows[-1]["path"], encoding="utf-8") as fh:
            self.assertEqual(sum(1 for ln in fh if ln.startswith(">")), 1)
        self.assertEqual(rows[-1]["accession"], "query:gene:HBA1 AND reviewed:true")
        self.assertEqual(rows[-1]["source"], "uniprotkb-stream")

    def test_search_refuses_huge_limit_without_flag(self):
        fake = FakeUniProt([])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-search", "--query", "reviewed:true", "--format", "tsv",
                           "--limit", str(im.HARD_LIMIT + 1)], fake)
        self.assertIn("--yes-large", str(ctx.exception))
        self.assertEqual(fake.gets, [])

    def test_proteome_uses_documented_stream_query(self):
        fake = FakeUniProt([FakeResp(FASTA, headers=up_headers())])
        self.run_main(["uniprot-proteome", "--upid", "UP000005640", "--format", "fasta"], fake)
        self.assertEqual(fake.gets[0]["params"]["query"], "proteome:UP000005640")
        _, rows = read_manifest(os.path.join(self.out, "manifest.tsv"))
        self.assertEqual(rows[-1]["accession"], "UP000005640")
        self.assertEqual(rows[-1]["format"], "fasta")

    def test_bad_upid_fails_before_any_network(self):
        fake = FakeUniProt([])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-proteome", "--upid", "UP123", "--format", "fasta"], fake)
        self.assertIn("not a proteome UPID", str(ctx.exception))
        self.assertEqual(fake.gets, [])
        self.assertEqual(fake.heads, [])

    # ------------------------------------------------------------- failures
    def test_truncated_stream_fails_against_x_total_results(self):
        one_record = b">" + FASTA.split(b">")[1]   # 1 record where X-Total-Results says 2
        fake = FakeUniProt([FakeResp(one_record, headers=up_headers(total=2))])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-search", "--query", "gene:HBA1", "--format", "fasta"], fake)
        self.assertIn("truncated", str(ctx.exception))
        self.assertIn("X-Total-Results", str(ctx.exception))

    def test_truncated_body_fails_against_content_length(self):
        fake = FakeUniProt([FakeResp(FASTA, headers=up_headers(total=2, length=len(FASTA) + 50))])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)
        self.assertIn("truncated", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(self.out, "manifest.tsv")),
                         "a failed fetch must not publish a manifest row")
        self.assertEqual(self.store_payloads(), [], "a failed fetch must not leave a store file")

    def test_html_body_fails_loudly(self):
        html = b"<!DOCTYPE html><html><body>Service unavailable</body></html>"
        fake = FakeUniProt([FakeResp(html, ctype="text/html; charset=utf-8",
                                    headers=up_headers())])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)
        self.assertIn("HTML", str(ctx.exception))

    def test_html_with_plain_content_type_is_caught_by_sniffing(self):
        fake = FakeUniProt([FakeResp(b"<html><body>proxy error</body></html>",
                                    ctype="text/plain;format=fasta", headers=up_headers())])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)
        self.assertIn("HTML", str(ctx.exception))

    def test_api_error_body_fails_loudly(self):
        fake = FakeUniProt([FakeResp(b"Error messages\nInvalid fields parameter value 'bogus'\n",
                                    status=200, ctype="text/plain;format=tsv",
                                    headers=up_headers())])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "tsv",
                           "--fields", "bogus"], fake)
        self.assertIn("error body", str(ctx.exception))

    def test_non_200_fails_loudly(self):
        fake = FakeUniProt([FakeResp(b"Error messages\nResource not found\n", status=404,
                                    headers=up_headers())])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)
        self.assertIn("HTTP 404", str(ctx.exception))

    def test_header_only_tsv_fails_as_empty(self):
        fake = FakeUniProt([FakeResp(b"Entry\tProtein names\n", ctype="text/plain;format=tsv",
                                    headers=up_headers(total=0))])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "tsv"], fake)
        self.assertIn("header-only TSV", str(ctx.exception))

    def test_zero_fasta_records_fails_as_empty(self):
        fake = FakeUniProt([FakeResp(b"", headers=up_headers(total=0))])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)
        self.assertIn("zero FASTA records", str(ctx.exception))

    def test_empty_json_results_fails_as_empty(self):
        fake = FakeUniProt([FakeResp(b'{"results": []}', ctype="application/json",
                                    headers=up_headers(total=0))])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "json"], fake)
        self.assertIn("empty result", str(ctx.exception))

    def test_missing_release_header_fails_loudly(self):
        fake = FakeUniProt([], head_headers={"x-uniprot-release-date": RELEASE_DATE})
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)
        self.assertIn("X-UniProt-Release", str(ctx.exception))
        self.assertEqual(fake.gets, [], "no payload fetch without a release scope")

    def test_missing_release_date_is_recorded_as_unknown(self):
        fake = FakeUniProt([FakeResp(FASTA, headers=up_headers(total=2, release_date=None,
                                                               length=len(FASTA)))])

        def head(url, params=None, headers=None, timeout=None):
            fake.heads.append({"url": url})
            return FakeResp(ctype="application/json",
                            headers={"x-uniprot-release": RELEASE})

        fake.head = head
        self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta"], fake)
        _, rows = read_manifest(os.path.join(self.out, "manifest.tsv"))
        self.assertIn("release-date=unknown", rows[-1]["tool"])

    def test_inactive_accessions_are_warned_not_fatal(self):
        fake = FakeUniProt([FakeResp(FASTA, headers=up_headers(total=3, length=len(FASTA)))])
        with open(self.ids_file, "w", encoding="utf-8") as fh:
            fh.write("P69905\nP0DPR3\nO0AAA0\n")
        _, err = self.run_main(["uniprot-fetch", "--ids-file", self.ids_file,
                                "--format", "fasta"], fake)
        self.assertIn("returned no record", err)
        _, rows = read_manifest(os.path.join(self.out, "manifest.tsv"))
        self.assertEqual(rows[-1]["cache"], "miss")

    def test_fields_rejected_for_fasta(self):
        fake = FakeUniProt([])
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["uniprot-fetch", "--ids-file", self.ids_file, "--format", "fasta",
                           "--fields", "accession"], fake)
        self.assertIn("--fields", str(ctx.exception))
        self.assertEqual(fake.gets, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
