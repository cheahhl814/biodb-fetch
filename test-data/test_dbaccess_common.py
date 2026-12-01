#!/usr/bin/env python3
"""Offline tests for scripts/dbaccess_common.py: manifest de-duplication and sidecar I/O.

Runs with plain `python3 -I test-data/test_dbaccess_common.py` (no network, no pytest).
The shared store is redirected to a temp dir and every manifest lives in a temp --outdir, so
nothing is written to the skill's own store/ or to the repo.

Row identity (the contract these tests pin down): (accession, source, path, cache). A re-run in
the same cache state appends nothing; a state transition (miss->hit, hit->miss, e.g. after
--refresh) appends one row per state, because "was this run served from the store or did it
download?" is part of what the manifest records. The store-global manifest de-duplicates on the
same key.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import warnings

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SKILL_DIR, "scripts"))

import dbaccess_common as c  # noqa: E402

TOOL = "dbaccess_common_test"


def read_manifest(path: str) -> list[list[str]]:
    with open(path, "r", encoding="utf-8") as fh:
        return [line.rstrip("\n").split("\t") for line in fh if line.strip()]


class StoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self._env_before = os.environ.get(c.STORE_ENV)
        os.environ[c.STORE_ENV] = os.path.join(self.tmp, "store")
        self.outdir = os.path.join(self.tmp, "out")
        os.makedirs(self.outdir, exist_ok=True)
        self.payload = os.path.join(self.tmp, "payload.tsv")
        with open(self.payload, "w", encoding="utf-8") as fh:
            fh.write("study\tcounters\n")

    def tearDown(self):
        if self._env_before is None:
            os.environ.pop(c.STORE_ENV, None)
        else:
            os.environ[c.STORE_ENV] = self._env_before
        self._tmp.cleanup()

    def row(self, cache="miss", **extra):
        row = {"accession": "MGYS00000001", "source": "mgnify",
               "url": "https://example.org/study.tsv", "path": self.payload,
               "tool": TOOL, "format": "tsv", "cache": cache}
        row.update(extra)
        return row

    # -- de-duplication -------------------------------------------------------------

    def test_identical_row_appended_twice_yields_one_row(self):
        c.manifest_append(self.outdir, [self.row()], TOOL)
        c.manifest_append(self.outdir, [self.row()], TOOL)
        rows = read_manifest(os.path.join(self.outdir, "manifest.tsv"))
        self.assertEqual(rows[0], c.MANIFEST_COLUMNS)
        self.assertEqual(len(rows), 2, f"expected header + 1 row, got {rows}")

    def test_duplicate_within_one_call_yields_one_row(self):
        c.manifest_append(self.outdir, [self.row(), self.row()], TOOL)
        rows = read_manifest(os.path.join(self.outdir, "manifest.tsv"))
        self.assertEqual(len(rows), 2, f"expected header + 1 row, got {rows}")

    def test_state_transition_appends_one_row_per_state(self):
        """Decision: `cache` belongs to the row identity — miss then hit is two rows, not a dup."""
        c.manifest_append(self.outdir, [self.row(cache="miss")], TOOL)
        c.manifest_append(self.outdir, [self.row(cache="hit")], TOOL)
        rows = read_manifest(os.path.join(self.outdir, "manifest.tsv"))
        self.assertEqual(len(rows), 3, f"expected header + 2 rows, got {rows}")
        idx = c.MANIFEST_COLUMNS.index("cache")
        self.assertEqual([r[idx] for r in rows[1:]], ["miss", "hit"])

    def test_refresh_miss_after_hit_appends_one_row(self):
        c.manifest_append(self.outdir, [self.row(cache="hit")], TOOL)
        c.manifest_append(self.outdir, [self.row(cache="miss", retrieval_date="2026-12-03T00:00:00Z")], TOOL)
        rows = read_manifest(os.path.join(self.outdir, "manifest.tsv"))
        self.assertEqual(len(rows), 3, f"expected header + 2 rows, got {rows}")
        idx = c.MANIFEST_COLUMNS.index("cache")
        self.assertEqual([r[idx] for r in rows[1:]], ["hit", "miss"])

    def test_repeated_state_after_transition_is_still_deduped(self):
        for cache in ("miss", "hit", "hit", "miss", "hit"):
            c.manifest_append(self.outdir, [self.row(cache=cache)], TOOL)
        rows = read_manifest(os.path.join(self.outdir, "manifest.tsv"))
        self.assertEqual(len(rows), 3, f"expected header + 2 rows, got {rows}")

    def test_refresh_with_changed_payload_replaces_row_not_stale(self):
        """A --refresh miss re-pulling changed content must update the md5 in place (no stale row)."""
        c.manifest_append(self.outdir, [self.row(cache="miss")], TOOL)
        with open(self.payload, "a", encoding="utf-8") as fh:
            fh.write("grown\t1\n")   # payload changed on disk, same store path
        c.manifest_append(self.outdir, [self.row(cache="miss")], TOOL)
        rows = read_manifest(os.path.join(self.outdir, "manifest.tsv"))
        self.assertEqual(len(rows), 2, f"expected header + 1 row, got {rows}")
        md5_i = c.MANIFEST_COLUMNS.index("md5")
        self.assertEqual(rows[1][md5_i], c.md5_of(self.payload))

    def test_distinct_path_or_source_appends(self):
        c.manifest_append(self.outdir, [self.row()], TOOL)
        c.manifest_append(self.outdir, [self.row(source="ena")], TOOL)
        c.manifest_append(self.outdir, [self.row(accession="MGYS00000002")], TOOL)
        rows = read_manifest(os.path.join(self.outdir, "manifest.tsv"))
        self.assertEqual(len(rows), 4, f"expected header + 3 rows, got {rows}")

    def test_prior_rows_are_preserved(self):
        prior = {
            "accession": "GCA_000001405.29", "source": "ncbi-datasets",
            "url": "https://example.org/gca.zip", "path": os.path.join(self.tmp, "gca.zip"),
            "md5": "0" * 32, "bytes": "12", "retrieval_date": "2026-01-01T00:00:00Z",
            "tool": "ncbi_datasets", "format": "zip", "contract_version": c.CONTRACT_VERSION,
            "cache": "miss",
        }
        mpath = os.path.join(self.outdir, "manifest.tsv")
        with open(mpath, "w", encoding="utf-8") as fh:
            fh.write("\t".join(c.MANIFEST_COLUMNS) + "\n")
            fh.write("\t".join(str(prior[k]) for k in c.MANIFEST_COLUMNS) + "\n")
        c.manifest_append(self.outdir, [self.row()], TOOL)
        rows = read_manifest(mpath)
        self.assertEqual(len(rows), 3, f"expected header + 2 rows, got {rows}")
        self.assertEqual(rows[0], c.MANIFEST_COLUMNS, "header must not be repeated")
        self.assertEqual(rows[1][0], "GCA_000001405.29", "prior row must be untouched")
        self.assertEqual(rows[2][0], "MGYS00000001")

    def test_store_manifest_dedupes_on_same_identity(self):
        c.manifest_append(self.outdir, [self.row()], TOOL)
        c.manifest_append(self.outdir, [self.row(retrieval_date="2026-12-04T00:00:00Z")], TOOL)
        rows = read_manifest(os.path.join(c.store_root(), "manifest.tsv"))
        self.assertEqual(rows[0], c.MANIFEST_COLUMNS)
        self.assertEqual(len(rows), 2, f"expected header + 1 store row, got {rows}")
        date_idx = c.MANIFEST_COLUMNS.index("retrieval_date")
        self.assertNotEqual(rows[1][date_idx], "2026-12-04T00:00:00Z",
                            "store rows keep the first-registered retrieval_date")

    def test_store_manifest_keeps_distinct_identities(self):
        c.manifest_append(self.outdir, [self.row()], TOOL)
        c.manifest_append(self.outdir, [self.row(accession="MGYS00000002")], TOOL)
        rows = read_manifest(os.path.join(c.store_root(), "manifest.tsv"))
        self.assertEqual(len(rows), 3, f"expected header + 2 store rows, got {rows}")

    def test_cache_hit_row_is_not_mirrored(self):
        c.manifest_append(self.outdir, [self.row(cache="hit")], TOOL)
        self.assertFalse(os.path.exists(os.path.join(c.store_root(), "manifest.tsv")))

    # -- sidecar I/O ----------------------------------------------------------------

    def test_sidecar_match_roundtrip_leaves_no_resource_warning(self):
        c.sidecar_write(self.payload)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.assertTrue(c.sidecar_match(self.payload))
            self.assertTrue(c.store_lookup(self.payload))
            self.assertFalse(c.sidecar_match(os.path.join(self.tmp, "absent.tsv")))
        leaked = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual([str(w.message) for w in leaked], [])

    def test_sidecar_mismatch_is_not_a_hit(self):
        c.sidecar_write(self.payload)
        with open(self.payload, "a", encoding="utf-8") as fh:
            fh.write("tampered\n")
        self.assertFalse(c.sidecar_match(self.payload))


if __name__ == "__main__":
    unittest.main(verbosity=2)
