#!/usr/bin/env python3
"""eDNA metabarcoding marker-reference retrieval under the manifest.tsv contract.

Retrieves taxonomic-assignment reference libraries by KEY:
  unite       UNITE v10.x general FASTA release (DOI 10.15156/BIO/<ver>) — static/dynamic, fungi/eukaryotes
              (PlutoF-managed; QIIME rescript get-unite-data mechanism)
  bold        per-record COI via the BOLD v5 portal API (portal.boldsystems.org/api) — preprocessor →
              summary → query → documents/<query_id>/download (public tier, keyless)
  mitohelper  Mitohelper Zenodo reference datasets (12S/COI/QIIME-compatible, Nov2025+ dedup vs MitoFish)
  silva       SILVA NR99 (direct https) — delegate curation to nf-edna reference-db; this executes
  pr2         PR2 releases (GitHub raw)
  midori2     MIDORI2 UNIQ (Zenodo, CC-BY-NC — surfaces the license before download)
  decipher    DECIPHER pre-trained trainingFiles (Google Drive — gdown; curl returns quota-exceeded HTML)

License rule: CC-BY-NC entries (MIDORI2) require --i-accept-license; this is the script-level
counterpart of nf-edna reference-db preflight SP5.

Usage examples:
  marker_refs.py unite --version 10.2 --taxon_group fungi --type static
  marker_refs.py bold --taxon Thunnus --i-accept-license
  marker_refs.py url --url https://example.org/ref.fasta --format fasta
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import shutil
import sys
import urllib.parse

import requests

from dbaccess_common import (CONTRACT_VERSION, HEADERS, RateLimiter, common_args,
                             fetch_to_file, manifest_append, now_utc, sidecar_match,
                             sidecar_write, store_payload_path)

TOOL = "dbaccess-marker_refs 1.0.0"
UNITE_DOI_BASE = "https://plutof.ut.ee/doi/10.15156/BIO"
# BOLD v5 portal API (the v4 https://boldsystems.org/index.php/API_Public/* endpoints 301-redirect
# to a 404 HTML page — found dead on 2026-12-02). Flow per https://portal.boldsystems.org/api:
# /api/query/preprocessor -> /api/summary -> /api/query -> /api/documents/<query_id>/download
BOLD_V5_BASE = "https://portal.boldsystems.org"
BOLD_V5_CAP = 1_000_000  # documented per-query download ceiling; larger sets need support@boldsystems.org
KNOWN_LICENSE = {"midori2": "CC-BY-NC (non-commercial only — surface before use)", "bold": "BOLD data terms (public records; bulk package needs an account)"}


def _fail(msg: str):
    raise SystemExit(msg)


def require_license(args, key: str) -> None:
    if key in KNOWN_LICENSE and not args.i_accept_license:
        _fail(f"License gate: {key} is {KNOWN_LICENSE[key]}. Re-run with --i-accept-license after reading the terms.")


def unite(args, outdir: str) -> list[dict]:
    """UNITE general FASTA release via DOI landing (10.15156/BIO/<id>); resolve to a file URL then fetch."""
    rate = RateLimiter(1.0)
    rate.wait()
    landing = f"{UNITE_DOI_BASE}/{args.doi_id or '2483911'}"
    resp = requests.get(landing, headers=HEADERS, timeout=(15, 300), allow_redirects=True)
    resp.raise_for_status()
    # UNITE publishes static/dynamic FASTA per (taxon_group, cluster). Take the link the user pinned,
    # else record the DOI page as the source and download the pinned file URL.
    if not args.file_url:
        _fail(f"pass --file-url (from the UNITE repository page {landing}) — PlutoF paginates per (version, taxon_group, cluster)")
    identity = {"slug": f"unite_{args.taxon_group}_{args.type}_{args.version}", "url": args.file_url}
    dest = store_payload_path("marker-references", identity, "fasta")
    _, cached = fetch_to_file(requests.Session(), args.file_url, dest, limiter=rate, skip_if_cached=not args.refresh)
    return [{"accession": f"UNITE {args.taxon_group} {args.version}", "source": "unite-plutof-doi",
             "url": args.file_url, "path": dest, "tool": TOOL, "format": "fasta",
             "cache": "hit" if cached else "miss"}]


def _bold_json(session, rate: RateLimiter, path: str, params: dict, what: str) -> dict:
    """GET a BOLD v5 JSON endpoint; fail loudly on non-200, HTML or non-JSON bodies."""
    rate.wait()
    resp = session.get(BOLD_V5_BASE + path, headers=HEADERS, params=params, timeout=(15, 120))
    body = resp.text or ""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    is_html = "html" in ctype or body.lstrip().startswith("<")
    if resp.status_code != 200:
        _fail(f"BOLD v5 {what} failed: HTTP {resp.status_code} from {path} — "
              f"{'an HTML error page' if is_html else repr(body[:200])}. "
              "The v4 boldsystems.org/index.php/API_Public/* endpoints were found dead on 2026-12-02; "
              f"docs: {BOLD_V5_BASE}/api/docs")
    if is_html:
        _fail(f"BOLD v5 {what} returned an HTML page instead of JSON (HTTP {resp.status_code}) — "
              f"{body[:120]!r}. docs: {BOLD_V5_BASE}/api/docs")
    try:
        payload = resp.json()
    except ValueError:
        _fail(f"BOLD v5 {what} returned a non-JSON body: {body[:200]!r}")
    if not isinstance(payload, dict):
        _fail(f"BOLD v5 {what} returned unexpected JSON ({type(payload).__name__}): {body[:200]!r}")
    return payload


def bold(args, outdir: str) -> list[dict]:
    """BOLD v5: resolve the taxon term, size the result, then stream the TSV export into the store."""
    require_license(args, "bold")
    taxon = (args.taxon or "").strip()
    # --taxon accepts a bare name (resolved as a tax: term) or explicit triplets, e.g.
    # "tax:genus:Thunnus;geo:country/ocean:Mexico" (semicolon-delimited, <=250 chars).
    query = taxon if ":" in taxon else f"tax:{taxon}"
    identity = {"slug": f"bold_{taxon.replace(' ', '_')}", "api": BOLD_V5_BASE + "/api",
                "taxon": taxon, "query": query}
    dest = store_payload_path("marker-references", identity, "tsv")
    row = {"accession": taxon, "source": "bold-api", "path": dest, "tool": TOOL, "format": "tsv",
           "url": f"{BOLD_V5_BASE}/api/query?query={urllib.parse.quote(query, safe=':;')}&extent=full"}
    if sidecar_match(dest) and not args.refresh:
        return [{**row, "cache": "hit"}]

    session = requests.Session()
    rate = RateLimiter(1.0)
    # 1. preprocessor: resolve to formal triplets (rejects ambiguous / unmatched terms with 400)
    pre = _bold_json(session, rate, "/api/query/preprocessor", {"query": query}, "preprocessor")
    matched = pre.get("successful_terms") or []
    failed = pre.get("failed_terms") or []
    if failed or not matched:
        _fail(f"BOLD v5 could not resolve query {query!r} (failed_terms={failed!r}) — "
              "pass --taxon as a name like 'Thunnus thynnus' or explicit triplets like tax:genus:Thunnus")
    canonical = ";".join(str(t.get("matched")) for t in matched)
    # 2. summary: size the query before pulling records (also the documented cap check)
    summary = _bold_json(session, rate, "/api/summary",
                         {"query": canonical, "fields": "marker_code"}, "summary")
    total = sum(v for group in summary.values() if isinstance(group, dict)
                for v in group.values() if isinstance(v, int))
    if total == 0:
        _fail(f"BOLD v5 returned 0 records for {canonical!r} — check the taxon name/spelling")
    if total > BOLD_V5_CAP:
        _fail(f"BOLD v5 query {canonical!r} matches {total} records, above the {BOLD_V5_CAP} per-query "
              "download cap — narrow --taxon (genus/species, add geo: triplets) or request the full set "
              "from support@boldsystems.org")
    # 3. query: mint the query_id token for the full extent (extent_limit: null = everything)
    q = _bold_json(session, rate, "/api/query", {"query": canonical, "extent": "full"}, "query")
    qid = q.get("query_id")
    if not qid:
        _fail(f"BOLD v5 query returned no query_id: {q!r}")
    # 4. documents/<query_id>/download: stream the BCDM TSV (includes nuc/marker_code/processid)
    rate.wait()
    dl = f"{BOLD_V5_BASE}/api/documents/{qid}/download"
    resp = session.get(dl, headers=HEADERS, params={"format": "tsv"}, timeout=(15, 600), stream=True)
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if resp.status_code != 200:
        _fail(f"BOLD v5 download failed: HTTP {resp.status_code} — {(resp.text or '')[:200]!r}")
    if "html" in ctype:
        _fail(f"BOLD v5 download returned an HTML page instead of TSV (HTTP {resp.status_code}) — "
              f"{(resp.text or '')[:120]!r}. docs: {BOLD_V5_BASE}/api/docs")
    tmp = dest + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(tmp)), exist_ok=True)
    head, written = b"", 0
    with open(tmp, "wb") as fh:
        for chunk in resp.iter_content(1 << 20):
            if len(head) < 65536:  # BCDM header is wide (~1 KB); keep enough to see line 1 + data
                head += chunk[:65536 - len(head)]
            fh.write(chunk)
            written += len(chunk)
    header_line = head.split(b"\n", 1)[0].decode("utf-8", "replace")
    error = None
    if head.lstrip().startswith(b"<"):
        error = f"BOLD v5 download returned HTML, not TSV: {head[:120]!r}"
    elif "processid" not in header_line.lower():
        error = f"BOLD v5 download is not the BCDM TSV export (first line {header_line[:120]!r})"
    elif b"\n" not in head or written <= len(header_line.encode("utf-8")) + 1:
        error = f"BOLD v5 returned no records for {canonical!r} (header only, {written} bytes)"
    if error:
        os.unlink(tmp)
        _fail(error)
    os.replace(tmp, dest)
    sidecar_write(dest)
    return [{**row, "cache": "miss"}]


def zenodo_reference(args, outdir: str) -> list[dict]:
    """MitoFish/Mitohelper/MIDORI2/CanFish/INBO — any pinned Zenodo/DOI record file."""
    if not args.doi_id or not args.file_url:
        _fail("zenodo refs need --doi-id (record id, e.g. 17602902) and --file-url (the file URL from the record)")
    identity = {"slug": f"zenodo_{args.doi_id}_{os.path.basename(args.file_url)}", "url": args.file_url}
    dest = store_payload_path("marker-references", identity, os.path.basename(args.file_url).rsplit(".", 1)[-1])
    _, cached = fetch_to_file(requests.Session(), args.file_url, dest, limiter=RateLimiter(0.5), skip_if_cached=not args.refresh)
    src = "mitohelper-zenodo" if args.key == "mitohelper" else f"{args.key}-zenodo"
    if args.key in KNOWN_LICENSE:
        require_license(args, args.key)
    ext = "fasta" if args.file_url.endswith((".fa", ".fasta", ".fas")) else "txt"
    return [{"accession": f"zenodo:{args.doi_id}", "source": src, "url": args.file_url,
             "path": dest, "tool": TOOL, "format": ext, "cache": "hit" if cached else "miss"}]


def decipher_drive(args, outdir: str) -> list[dict]:
    """DECIPHER pre-trained trainingFiles live on Google Drive — gdown, never bare curl."""
    if not shutil.which("gdown") and args.file_id is None:
        _fail("gdown not on PATH — run via `pixi run python3 …/marker_refs.py` (gdown is in pixi.toml)")
    if not args.drive_id and not args.file_id:
        _fail("need --drive-id (Google Drive file id) or --file-url 'https://drive.google.com/...'")
    url = args.file_url or f"gdrive:{args.drive_id}"
    identity = {"slug": f"decipher_{args.drive_id or 'file'}", "url": url, "kind": "rds"}
    dest = store_payload_path("marker-references", identity, "rds")
    if sidecar_match(dest) and not args.refresh:
        return [{"accession": args.drive_id, "source": "decipher-gdrive",
                 "url": url, "path": dest, "tool": TOOL, "format": "fasta", "cache": "hit"}]
    cmd = ["gdown", args.drive_id, "-O", dest] if args.drive_id else [
        "gdown", args.file_url, "-O", dest]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode == 0:
        sidecar_write(dest)
    err = proc.stderr.decode(errors="replace")
    if "quota" in err.lower() or proc.returncode != 0:
        raise SystemExit(f"gdown failed ({err.strip()[:200]}) — Drive quota or wrong id; retry later or mirror per nf-edna reference-db")
    return [{"accession": args.drive_id, "source": "decipher-gdrive",
             "url": url, "path": dest, "tool": TOOL, "format": "fasta", "cache": "miss"}]


def generic_url(args, outdir: str) -> list[dict]:
    if not args.url:
        _fail("url subcommand needs --url")
    ext = os.path.splitext(os.path.basename(args.url))[1] or ".txt"
    identity = {"slug": f"url_{os.path.basename(args.url)}", "url": args.url}
    dest = store_payload_path("marker-references", identity, ext.lstrip("."))
    _, cached = fetch_to_file(requests.Session(), args.url, dest, skip_if_cached=not args.refresh)
    fmt = {"fasta": "fasta", ".fa": "fasta", ".fas": "fasta"}.get(ext, "txt")
    return [{"accession": args.url.split("/")[-1], "source": args.source, "url": args.url,
             "path": dest, "tool": TOOL, "format": fmt, "cache": "hit" if cached else "miss"}]


def main() -> int:
    ap = argparse.ArgumentParser(description="eDNA marker reference retrieval under the manifest.tsv contract")
    common_args(ap)
    ap.add_argument("key", choices=["unite", "bold", "mitohelper", "zenodo", "silva", "pr2", "midori2", "decipher", "url"])
    ap.add_argument("--doi-id", help="UNITE doi suffix or Zenodo record id")
    ap.add_argument("--file-url", help="pinned download URL (unite/bold/mitohelper/zenodo keys)")
    ap.add_argument("--url", help="generic url subcommand: the URL to fetch (generic_url reads this attribute)")
    ap.add_argument("--taxon-group", default="fungi", help="UNITE taxon group")
    ap.add_argument("--type", default="static", help="UNITE variant: static|dynamic")
    ap.add_argument("--version", default="10.2", help="UNITE version")
    ap.add_argument("--taxon", help="BOLD taxon query")
    ap.add_argument("--drive-id", help="Google Drive file id (gdown)")
    ap.add_argument("--source", default="web-url", help="label for the url subcommand's manifest source column")
    ap.add_argument("--i-accept-license", action="store_true", help="explicit acceptance of non-commercial / account terms")
    args = ap.parse_args()
    args.outdir = args.outdir.rstrip("/") or "./work/database-access"
    os.makedirs(args.outdir, exist_ok=True)

    if args.key in ("unite",):
        rows = unite(args, args.outdir)
    elif args.key == "bold":
        if not args.taxon:
            _fail("bold needs --taxon")
        rows = bold(args, args.outdir)
    elif args.key in ("decipher",):
        rows = decipher_drive(args, args.outdir)
    elif args.key == "url":
        rows = generic_url(args, args.outdir)
    else:
        rows = zenodo_reference(args, args.outdir)
    mpath = manifest_append(args.outdir, rows, TOOL)
    print(json.dumps({"rows": len(rows), "license_notes": [KNOWN_LICENSE.get(args.key, "-")]}))
    print(mpath)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())