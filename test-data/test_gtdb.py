#!/usr/bin/env python3
"""Offline test for scripts/gtdb_fetch.py (GTDB releases under the manifest.tsv contract).

Runs with plain `python3 -I test-data/test_gtdb.py` — no network, no pytest:
requests is mocked, the shared store is redirected to a temp dir, and the canned pages are the
shapes the live mirrors return (verified 2026-12-02 with HEAD/range reads):

  /releases/                            nginx autoindex: latest/ + release<NNN>/
  /releases/latest/VERSION.txt          "v232\\n\\nReleased Apr 15, 2026\\n"
  /releases/release232/                 "232.0/"
  /releases/release232/232.0/           bac120_taxonomy_r232.tsv[.gz], *_metadata_r232.tsv.gz, ...
  .../genomic_files_reps/               <domain>_ssu_reps_r232.fna.gz
"""

from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import gtdb_fetch as gf  # noqa: E402

BASE = gf.DEFAULT_BASE
TAXO = b"accession\tlineage\nGB_GCA_000001.1\td__Bacteria;p__Firmicutes;c__Bacilli\n"
TAXO_GZ = gzip.compress(TAXO, mtime=0)
SSU = b">GB_GCA_000001.1 ~16S ribosomal RNA\nACGTACGTACGT\n"
SSU_GZ = gzip.compress(SSU, mtime=0)

REL232 = f"{BASE}/releases/release232/232.0/"
REL226 = f"{BASE}/releases/release226/226.0/"


def _index(*entries):
    """An nginx autoindex page (relative hrefs, one per line)."""
    return "".join(f'<a href="{e}">{e}</a><br>\n' for e in entries)


def _tree(rel: int) -> dict[str, str]:
    """Pages for one release: outer dir, body dir, reps dir."""
    return {
        f"{BASE}/releases/release{rel}/": _index("../", f"{rel}.0/"),
        f"{BASE}/releases/release{rel}/{rel}.0/": _index(
            "../", "auxillary_files/", "genomic_files_reps/", "MD5SUM.txt", "VERSION.txt",
            f"ar53_metadata_r{rel}.tsv.gz", f"ar53_taxonomy_r{rel}.tsv",
            f"ar53_taxonomy_r{rel}.tsv.gz", f"bac120_metadata_r{rel}.tsv.gz",
            f"bac120_taxonomy_r{rel}.tsv", f"bac120_taxonomy_r{rel}.tsv.gz"),
        f"{BASE}/releases/release{rel}/{rel}.0/genomic_files_reps/": _index(
            "../", f"ar53_ssu_reps_r{rel}.fna.gz", f"bac120_ssu_reps_r{rel}.fna.gz",
            f"gtdb_genomes_reps_r{rel}.tar.gz"),
    }


PAGES = {
    f"{BASE}/releases/": _index(
        "../", "latest/", "release202/", "release220/", "release226/", "release232/", "temporary/"),
    f"{BASE}/releases/latest/VERSION.txt": "v232\n\nReleased Apr 15, 2026\n",
    **_tree(232),
    **_tree(226),
}


class FakeResp:
    """Minimal requests.Response stand-in (status, headers, text, iter_content)."""

    def __init__(self, text="", body=None, status=200, ctype="text/html; charset=utf-8"):
        self.status_code = status
        self.text = text
        self.content = body if body is not None else text.encode("utf-8")
        self.headers = {"Content-Type": ctype}

    def iter_content(self, size=1 << 20):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]


def _as_set(value):
    """A URL string is ONE entry, not a set of characters (easy test-fixture trap)."""
    if value is None:
        return set()
    return {value} if isinstance(value, str) else set(value)


class FakeSession:
    """Routes listing pages, payload URLs and scripted misses; records every call."""

    def __init__(self, payloads=None, missing=(), not_gzip=(), empty=(), fail_on=None):
        self.calls = []
        self.payloads = payloads or {
            f"{REL232}bac120_taxonomy_r232.tsv.gz": TAXO_GZ,
            f"{REL232}ar53_taxonomy_r232.tsv.gz": TAXO_GZ,
            f"{REL232}bac120_metadata_r232.tsv.gz": TAXO_GZ,
            f"{REL232}genomic_files_reps/bac120_ssu_reps_r232.fna.gz": SSU_GZ,
            f"{REL232}genomic_files_reps/ar53_ssu_reps_r232.fna.gz": SSU_GZ,
            f"{REL226}bac120_taxonomy_r226.tsv.gz": TAXO_GZ,
        }
        self.missing = _as_set(missing)
        self.not_gzip = _as_set(not_gzip)
        self.empty = _as_set(empty)
        self.fail_on = _as_set(fail_on)

    def get(self, url, headers=None, params=None, timeout=None, stream=False):
        self.calls.append((url, bool(stream)))
        if url in self.fail_on:
            raise requests.ConnectionError(f"connection refused: {url}")
        if url in self.missing:
            return FakeResp("<html><body><h1>404 Not Found</h1></body></html>",
                            status=404, ctype="text/html")
        if url in self.empty:
            return FakeResp("", body=b"", ctype="application/octet-stream")
        if url in self.not_gzip:
            return FakeResp("", body=b"plain text served under a .gz name",
                            ctype="application/octet-stream")
        if url in self.payloads:
            return FakeResp("", body=self.payloads[url], ctype="application/octet-stream")
        if url in PAGES:
            return FakeResp(PAGES[url])
        raise AssertionError(f"unexpected URL: {url}")

    def head(self, url, headers=None, params=None, timeout=None):
        self.calls.append((url, "HEAD"))
        if url in self.missing:
            return FakeResp("<html><body>404 Not Found</body></html>", status=404, ctype="text/html")
        if url in self.payloads:
            resp = FakeResp("", body=self.payloads[url], ctype="application/octet-stream")
            resp.headers["Content-Length"] = str(len(self.payloads[url]))
            return resp
        raise AssertionError(f"unexpected HEAD: {url}")

    def payload_calls(self):
        """GETs of a payload file (HEAD probes and listing reads excluded)."""
        return [u for u, stream in self.calls
                if stream != "HEAD" and u.endswith((".gz", ".tsv", ".fna"))]


class NoRateLimiter:
    def __init__(self, *a, **k):
        pass

    def wait(self):
        pass


def read_manifest(path):
    with open(path, encoding="utf-8") as fh:
        lines = [line.rstrip("\n").split("\t") for line in fh if line.strip()]
    return lines[0], [dict(zip(lines[0], row)) for row in lines[1:]]


class GtdbFetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gtdb-")
        self.out = os.path.join(self.tmp, "out")
        self.store = os.path.join(self.tmp, "store")
        self._env = mock.patch.dict(os.environ, {"BIODB_FETCH_STORE": self.store})
        self._env.start()
        self._rate = mock.patch.object(gf, "RateLimiter", NoRateLimiter)
        self._rate.start()

    def tearDown(self):
        self._rate.stop()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _store_files(self):
        root = os.path.join(self.store, "gtdb-releases")
        if not os.path.isdir(root):
            return []
        return sorted(os.listdir(root))

    def _main(self, argv, session):
        with mock.patch.object(gf.requests, "Session", return_value=session):
            return gf.main(argv + ["--outdir", self.out])

    # ---------------------------------------------------------------- resolution
    def test_releases_lists_and_resolves_latest(self):
        session = FakeSession()
        rows = gf.cmd_releases(session, mock.Mock(release="latest"), BASE)
        row = rows[0]
        self.assertEqual(row["accession"], "gtdb_r232_release_resolution")
        self.assertEqual(row["source"], "gtdb-releases")
        self.assertEqual(row["url"], f"{BASE}/releases/latest/VERSION.txt")
        self.assertEqual(row["path"], "-")
        self.assertEqual(session.payload_calls(), [])
        self.assertEqual(gf.list_releases(session, BASE), [202, 220, 226, 232])

    def test_latest_resolves_to_concrete_release_and_url(self):
        session = FakeSession()
        self.assertEqual(gf.resolve_release(session, BASE, "latest", [202, 226, 232]),
                         (232, f"{BASE}/releases/latest/VERSION.txt"))
        self.assertEqual(gf.resolve_release(session, BASE, "r226", [202, 226, 232]), (226, "-"))
        self.assertEqual(gf.release_dir(session, BASE, 232), REL232)

    def test_unreachable_mirror_fails_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            gf.list_releases(FakeSession(fail_on=f"{BASE}/releases/"), BASE)  # str, not list
        msg = str(ctx.exception)
        self.assertIn("unreachable", msg)
        self.assertIn(f"{BASE}/releases/", msg)

    def test_unknown_release_fails_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            gf.resolve_release(FakeSession(), BASE, "999", [202, 232])
        self.assertIn("not published", str(ctx.exception))

    # ---------------------------------------------------------------- manifest rows
    def test_manifest_row_fields_miss_then_hit(self):
        session = FakeSession()
        self._main(["taxonomy", "--release", "latest", "--domain", "bac120",
                    "--i-accept-license"], session)
        mpath = os.path.join(self.out, "manifest.tsv")
        header, entries = read_manifest(mpath)
        self.assertEqual(header[-2:], ["contract_version", "cache"])
        self.assertEqual(len(entries), 1)
        miss = entries[0]
        self.assertEqual(miss["contract_version"], "2")
        self.assertEqual(miss["accession"], "gtdb_r232_bac120_taxonomy")
        self.assertEqual(miss["source"], "gtdb-releases")
        self.assertEqual(miss["url"], f"{REL232}bac120_taxonomy_r232.tsv.gz")
        self.assertEqual(miss["format"], "tsv.gz")
        self.assertEqual(miss["cache"], "miss")
        self.assertEqual(miss["md5"], hashlib.md5(TAXO_GZ).hexdigest())
        self.assertEqual(miss["bytes"], str(len(TAXO_GZ)))
        path = miss["path"]
        self.assertTrue(path.endswith(".tsv.gz"))
        self.assertTrue(path.startswith(os.path.join(self.store, "gtdb-releases")))
        self.assertIn("r232_bac120_taxonomy", os.path.basename(path))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), TAXO_GZ)
        self.assertTrue(os.path.exists(path + ".sha256"))

        second = FakeSession()
        self._main(["taxonomy", "--release", "232", "--domain", "bac120",
                    "--i-accept-license"], second)
        self.assertEqual(second.payload_calls(), [])  # store hit: no payload re-download
        _, entries = read_manifest(mpath)
        self.assertEqual([e["cache"] for e in entries], ["miss", "hit"])
        self.assertEqual({e["md5"] for e in entries}, {hashlib.md5(TAXO_GZ).hexdigest()})
        self.assertEqual({e["path"] for e in entries}, {path})

    def test_both_domains_two_rows_and_releases_never_mix(self):
        self._main(["taxonomy", "--release", "232", "--domain", "both",
                    "--i-accept-license"], FakeSession())
        _, entries = read_manifest(os.path.join(self.out, "manifest.tsv"))
        self.assertEqual(sorted(e["accession"] for e in entries),
                         ["gtdb_r232_ar53_taxonomy", "gtdb_r232_bac120_taxonomy"])
        r232_paths = {e["path"] for e in entries}
        # a different release must never reuse the r232 store slots
        self._main(["taxonomy", "--release", "226", "--domain", "bac120",
                    "--i-accept-license"], FakeSession())
        _, entries = read_manifest(os.path.join(self.out, "manifest.tsv"))
        r226 = [e for e in entries if e["accession"] == "gtdb_r226_bac120_taxonomy"][0]
        self.assertNotIn(r226["path"], r232_paths)
        self.assertIn("r226", os.path.basename(r226["path"]))

    def test_ssu_and_metadata_fetch_reps_dir(self):
        self._main(["ssu", "--release", "232", "--i-accept-license"], FakeSession())
        _, entries = read_manifest(os.path.join(self.out, "manifest.tsv"))
        self.assertEqual({e["format"] for e in entries}, {"fasta.gz"})
        self.assertTrue(all("/genomic_files_reps/" in e["url"] for e in entries))
        self.assertEqual(len(entries), 2)  # ssu defaults to both domains

        self._main(["metadata", "--release", "232", "--domain", "bac120",
                    "--i-accept-license"], FakeSession())
        _, entries = read_manifest(os.path.join(self.out, "manifest.tsv"))
        meta = [e for e in entries if e["accession"] == "gtdb_r232_bac120_metadata"][0]
        self.assertEqual(meta["format"], "tsv.gz")
        self.assertEqual(meta["url"], f"{REL232}bac120_metadata_r232.tsv.gz")

    def test_dry_run_records_url_without_transfer(self):
        session = FakeSession()
        self._main(["metadata", "--release", "232", "--domain", "bac120", "--dry-run",
                    "--i-accept-license"], session)
        _, entries = read_manifest(os.path.join(self.out, "manifest.tsv"))
        self.assertEqual(entries[0]["path"], "-")
        self.assertEqual(entries[0]["cache"], "-")
        self.assertEqual(entries[0]["url"], f"{REL232}bac120_metadata_r232.tsv.gz")
        self.assertEqual(session.payload_calls(), [])
        self.assertEqual([u for u, m in session.calls if m == "HEAD"],
                         [f"{REL232}bac120_metadata_r232.tsv.gz"])  # HEAD only, no transfer

    # ---------------------------------------------------------------- guards
    def test_license_gate_refuses_without_flag(self):
        session = FakeSession()
        with self.assertRaises(SystemExit) as ctx:
            self._main(["taxonomy", "--release", "232", "--domain", "bac120"], session)
        msg = str(ctx.exception)
        self.assertIn("CC-BY-SA-4.0", msg)
        self.assertIn("--i-accept-license", msg)
        self.assertEqual(session.calls, [])  # gated before any network I/O
        self.assertFalse(os.path.exists(self.out))

    def test_html_404_payload_fails_loudly(self):
        missing = f"{REL232}bac120_taxonomy_r232.tsv.gz"
        session = FakeSession(missing=[missing])
        with self.assertRaises(SystemExit) as ctx:
            self._main(["taxonomy", "--release", "232", "--domain", "bac120",
                        "--i-accept-license"], session)
        msg = str(ctx.exception)
        self.assertIn("404", msg)
        self.assertIn("HTML", msg)
        self.assertIn("bac120_taxonomy_r232.tsv.gz", msg)
        self.assertEqual(self._store_files(), [])

    def test_missing_file_in_index_fails_loudly(self):
        """r202 publishes no SSU reps file: the loud error names what was looked for."""
        r202 = f"{BASE}/releases/release202/202.0/"
        pages = {f"{BASE}/releases/release202/": _index("../", "202.0/"),
                 r202: _index("../", "MD5SUM", "ar122_taxonomy_r202.tsv",
                              "bac120_taxonomy_r202.tsv"),
                 r202 + "genomic_files_reps/": _index("../", "gtdb_genomes_reps_r202.tar.gz")}
        with mock.patch.dict(PAGES, pages):
            with self.assertRaises(SystemExit) as ctx:
                gf.resolve_file(FakeSession(), BASE, 202, "bac120", "ssu", r202)
        msg = str(ctx.exception)
        self.assertIn("no ssu file", msg)
        self.assertIn("bac120_ssu_reps_r202", msg)

    def test_non_gzip_body_under_gz_name_fails_loudly(self):
        url = f"{REL232}bac120_taxonomy_r232.tsv.gz"
        session = FakeSession(not_gzip=[url])
        with self.assertRaises(SystemExit) as ctx:
            self._main(["taxonomy", "--release", "232", "--domain", "bac120",
                        "--i-accept-license"], session)
        self.assertIn("not gzip", str(ctx.exception))
        self.assertEqual(self._store_files(), [])  # no .part / payload left behind

    def test_truncated_gzip_fails_loudly(self):
        url = f"{REL232}bac120_taxonomy_r232.tsv.gz"
        session = FakeSession(payloads={url: TAXO_GZ[:20]})
        with self.assertRaises(SystemExit) as ctx:
            self._main(["taxonomy", "--release", "232", "--domain", "bac120",
                        "--i-accept-license"], session)
        self.assertIn("not valid gzip", str(ctx.exception))

    def test_empty_payload_fails_loudly(self):
        url = f"{REL232}bac120_taxonomy_r232.tsv.gz"
        session = FakeSession(empty=[url])
        with self.assertRaises(SystemExit) as ctx:
            self._main(["taxonomy", "--release", "232", "--domain", "bac120",
                        "--i-accept-license"], session)
        self.assertIn("empty or truncated", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
