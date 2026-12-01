#!/usr/bin/env python3
"""ID mapping + UniProtKB record retrieval under the manifest.tsv contract.

Routing rule: BioMart for bulk ID mapping (>5K IDs — one query, never a per-ID REST loop);
UniProt for protein-centric mappings, current-accession resolution and record/sequence
retrieval; Ensembl REST for single lookups only.

UniProtKB records (endpoints + limits live-verified 2026-12-02 against rest.uniprot.org):
  * id lists  -> /uniprotkb/accessions (the documented list endpoint; the query endpoint
    rejects more than 100 OR terms — "Maximum allowed is 100" — and an over-long
    accessions= URL returns HTTP 414 above ~7 KB encoded, so ids are chunked by encoded
    length and the chunks are merged into ONE store file per request identity)
  * queries   -> /uniprotkb/stream (no pagination; documented cap 10,000,000 entries;
    the documented `size` parameter is ignored here, so --limit stops the read early)
  * proteomes -> /uniprotkb/stream?query=proteome:UP000005640

Every record request is release-scoped: X-UniProt-Release comes from a HEAD probe (for the
cache lookup) and from the payload response itself; it is recorded in the manifest `tool`
column and folded into the store identity, so a new UniProt release is a cache miss by
construction. A missing X-UniProt-Release is a hard failure rather than an "unknown" scope.

Licence: UniProt is CC BY 4.0 (https://www.uniprot.org/help/license) — attribution is
surfaced as a note, never a gate (--i-accept-license style gating is for non-commercial
licences such as CC BY-NC, e.g. MIDORI2).

Subcommands:
  biomart           --ids-file <txt one-per-line> --from <attr> --to <attr> [--dataset name]
  uniprot           --ids-file <txt one-per-line> [--from-id <db>] [--to-id <db>]
  uniprot-fetch     --ids-file <txt one-per-line> --format fasta|tsv|json [--fields a,b,c]
  uniprot-search    --query '<UniProt query>' --format fasta|tsv|json [--fields a,b]
                    [--limit N] [--yes-large]
  uniprot-proteome  --upid UP000005640 --format fasta|tsv
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse

import requests

from dbaccess_common import (HEADERS, RateLimiter, common_parser, manifest_append, now_utc,
                             sidecar_match, sidecar_write, store_payload_path)

TOOL = "dbaccess-idmap 1.0.0"
UNIPROT = "https://rest.uniprot.org"
UNIPROT_TIMEOUT = (15, 600)
# byte-exact Content-Length accounting: without `identity` requests asks for gzip and urllib3
# transparently inflates the body, so a length comparison would always look truncated
UNIPROT_HEADERS = {**HEADERS, "Accept-Encoding": "identity"}
CHUNK_MAX_ACCESSIONS = 500   # verified-safe per request (swagger documents no integer cap)
CHUNK_ENCODED_BUDGET = 4000  # accessions= param budget; live HTTP 414 lands around 7 KB encoded
DEFAULT_LIMIT = 500          # uniprot-search default
HARD_LIMIT = 100_000         # uniprot-search refuses above this without --yes-large
EXTS = {"fasta": "fasta", "tsv": "tsv", "json": "json"}
LICENCE_NOTE = "UniProt data is CC BY 4.0 (https://www.uniprot.org/help/license) - attribute UniProt"


def read_ids(path: str) -> list[str]:
    return [ln.strip() for ln in open(path, encoding="utf-8") if ln.strip() and not ln.startswith("#")]


# ----------------------------- UniProtKB records ----------------------------

def _header(resp, name: str) -> str:
    """Case-insensitive header lookup (works for requests' CaseInsensitiveDict and for dicts)."""
    for key, value in (resp.headers or {}).items():
        if key.lower() == name.lower():
            return str(value).strip()
    return ""


def _int_header(resp, name: str) -> int | None:
    raw = _header(resp, name)
    return int(raw) if raw.isdigit() else None


def _snippet(body: bytes, limit: int = 200) -> str:
    return body[:limit].decode("utf-8", "replace").replace("\n", " ").strip()


def _fail(msg: str):
    raise SystemExit(f"uniprot: {msg}")


def uniprot_release() -> dict[str, str]:
    """(release, release_date) of live UniProtKB, from a cheap HEAD probe.

    The pair is part of every record-store identity, so cached payloads stay release-scoped.
    A missing X-UniProt-Release is fatal: caching under an 'unknown' release would let
    stale-release files pass as current. X-UniProt-Release-Date is recorded as 'unknown'
    when absent (live responses sometimes omit it)."""
    try:
        resp = requests.head(f"{UNIPROT}/uniprotkb/search",
                             params={"query": "reviewed:true", "size": 1},
                             headers=UNIPROT_HEADERS, timeout=(15, 60))
    except requests.RequestException as err:
        _fail(f"release probe failed: {err}")
    if resp.status_code != 200:
        _fail(f"release probe HTTP {resp.status_code} from {UNIPROT}/uniprotkb/search")
    release = _header(resp, "X-UniProt-Release")
    if not release:
        _fail("X-UniProt-Release header absent on the release probe - refusing to cache "
              "release-unscoped records")
    return {"release": release, "release_date": _header(resp, "X-UniProt-Release-Date") or "unknown"}


def _tool_tag(rel: dict[str, str]) -> str:
    """Manifest `tool` value — carries the UniProt release (contract v2 has no release column)."""
    return f"{TOOL} uniprot-release={rel['release']} release-date={rel['release_date']}"


def _guarded_body(resp, url: str) -> bytes:
    """Whole-body guards: status, HTML, UniProt error text, Content-Length truncation."""
    body = resp.content or b""
    head = body[:200].lstrip()
    ctype = _header(resp, "Content-Type").lower()
    if resp.status_code != 200:
        _fail(f"HTTP {resp.status_code} from {url}: {_snippet(body)}")
    if "html" in ctype or head.startswith(b"<"):
        _fail(f"HTML body from {url} (not a UniProt payload): {_snippet(body)}")
    if head.startswith(b"Error messages"):
        _fail(f"UniProt error body from {url}: {_snippet(body)}")
    length = _int_header(resp, "Content-Length")
    if length is not None and len(body) != length:
        _fail(f"truncated body from {url}: {len(body)} of {length} bytes")
    return body


def _open_stream(url: str, params: dict):
    resp = requests.get(url, params=params, headers=UNIPROT_HEADERS, stream=True,
                        timeout=UNIPROT_TIMEOUT)
    meta = {"total": _int_header(resp, "X-Total-Results"),
            "length": _int_header(resp, "Content-Length"),
            "release": _header(resp, "X-UniProt-Release"),
            "release_date": _header(resp, "X-UniProt-Release-Date") or "unknown"}
    if resp.status_code != 200:
        _fail(f"HTTP {resp.status_code} from {url}: {_snippet(resp.content or b'')}")
    ctype = _header(resp, "Content-Type").lower()
    if "html" in ctype:
        _fail(f"HTML content-type from {url}: {ctype}")
    return resp, meta


def _stream_text(url: str, params: dict, dest: str, fmt: str, limit: int | None = None,
                 total_semantics: str = "entities") -> dict:
    """Stream a FASTA/TSV response into dest, counting records byte-exactly.

    Fails loudly on: non-200, HTML/error bodies, first line that contradicts the format,
    empty payload (header-only TSV / zero FASTA records), a short body against
    Content-Length, and a record count that disagrees with X-Total-Results.
    `total_semantics` says what X-Total-Results counts: 'entities' (true result count, e.g.
    stream/search) or 'requested' (/uniprotkb/accessions reports the accessions supplied,
    so a shortfall means inactive/obsolete accessions, reported as a warning + count).
    `limit` stops the read after N records (the documented `size` param is ignored by stream).
    """
    resp, meta = _open_stream(url, params)
    tmp = dest + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(tmp)), exist_ok=True)
    records = 0
    received = 0
    limited = False
    buf = b""
    saw_header = False
    checked_first = False

    with open(tmp, "wb") as fh:
        def handle(line: bytes) -> bool:
            nonlocal records, saw_header, checked_first
            text = line.decode("utf-8", "replace")
            if not checked_first and text.strip():
                checked_first = True
                stripped = text.lstrip()
                if stripped.startswith("<"):
                    _fail(f"HTML body from {url}: {stripped[:120]}")
                if stripped.startswith("Error messages"):
                    _fail(f"UniProt error body from {url}: {stripped[:200]}")
                if fmt == "fasta" and not stripped.startswith(">"):
                    _fail(f"not a FASTA payload from {url}: {stripped[:120]}")
            if fmt == "tsv" and not saw_header:
                saw_header = True
                fh.write(line + b"\n")
                return False
            if fmt == "fasta" and not text.startswith(">"):
                fh.write(line + b"\n")  # sequence line of the current record
                return False
            if limit is not None and records >= limit:
                return True
            records += 1
            fh.write(line + b"\n")
            return False

        for chunk in resp.iter_content(1 << 16):
            received += len(chunk)
            buf += chunk
            while True:
                cut = buf.find(b"\n")
                if cut < 0:
                    break
                line, buf = buf[:cut], buf[cut + 1:]
                if handle(line):
                    limited = True
                    break
            if limited:
                break
        if not limited and buf and handle(buf):
            limited = True

    if not limited:
        length = meta["length"]
        if length is not None and received != length:
            _fail(f"truncated stream from {url}: {received} of {length} bytes")
    if fmt == "tsv" and not saw_header:
        _fail(f"empty payload from {url} (no TSV header)")
    if records == 0:
        what = "header-only TSV" if fmt == "tsv" else "zero FASTA records"
        _fail(f"empty result from {url} ({what})")
    missing = _total_check(url, records, meta["total"], total_semantics, limited)
    os.replace(tmp, dest)
    return {"records": records, "bytes": os.path.getsize(dest), "limited": limited,
            "missing": missing, "total": meta["total"], "release": meta["release"],
            "release_date": meta["release_date"]}


def _total_check(url: str, records: int, total: int | None, semantics: str,
                 limited: bool) -> int:
    """Compare the record count with X-Total-Results; return the inactive-accession count."""
    if total is None or limited:
        return 0
    if semantics == "entities":
        if records != total:
            _fail(f"truncated stream from {url}: {records} of {total} records (X-Total-Results)")
        return 0
    if records > total:
        _fail(f"inconsistent response from {url}: {records} records > {total} accessions requested")
    if records < total:
        print(f"uniprot: warning: {total - records} of {total} accession(s) returned no record "
              f"(inactive/obsolete) for {url}", file=sys.stderr)
        return total - records
    return 0


def _write_json(url: str, params: dict, dest: str, limit: int | None = None,
                total_semantics: str = "entities") -> dict:
    """Fetch a JSON result set into dest ({"results": [...]}), applying --limit client-side."""
    resp = requests.get(url, params=params, headers=UNIPROT_HEADERS, timeout=UNIPROT_TIMEOUT)
    body = _guarded_body(resp, url)
    meta = {"total": _int_header(resp, "X-Total-Results"),
            "release": _header(resp, "X-UniProt-Release"),
            "release_date": _header(resp, "X-UniProt-Release-Date") or "unknown"}
    try:
        doc = json.loads(body)
    except json.JSONDecodeError as err:
        _fail(f"unparseable JSON from {url}: {err}: {_snippet(body)}")
    results = doc.get("results") if isinstance(doc, dict) else doc
    if not isinstance(results, list) or not results:
        _fail(f"empty result from {url} (no JSON results)")
    n_raw = len(results)
    limited = False
    if limit is not None and n_raw > limit:
        results = results[:limit]
        limited = True
    missing = _total_check(url, n_raw, meta["total"], total_semantics, limited)
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    tmp = dest + ".part"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"results": results}, fh)
    os.replace(tmp, dest)
    return {"records": len(results), "bytes": os.path.getsize(dest), "limited": limited,
            "missing": missing, "total": meta["total"], "release": meta["release"],
            "release_date": meta["release_date"]}


def _release_guard(stats: dict, rel: dict[str, str], url: str) -> dict[str, str]:
    """The payload's own release must match the probed release the cache key was built from."""
    live = stats.get("release") or ""
    if live and live != rel["release"]:
        _fail(f"release changed mid-request from {url}: probed {rel['release']}, served {live}")
    return rel


def chunk_ids(ids: list[str], max_n: int = CHUNK_MAX_ACCESSIONS,
              budget: int = CHUNK_ENCODED_BUDGET) -> list[list[str]]:
    """Split ids so each request's encoded accessions= parameter stays under the URL cap."""
    chunks: list[list[str]] = []
    cur: list[str] = []
    size = 0
    for acc in ids:
        cost = len(urllib.parse.quote(acc)) + (1 if cur else 0)
        if cur and (len(cur) >= max_n or size + cost > budget):
            chunks.append(cur)
            cur, size = [], 0
            cost = len(urllib.parse.quote(acc))
        cur.append(acc)
        size += cost
    if cur:
        chunks.append(cur)
    return chunks


def _fetch_params(chunk: list[str], fmt: str, fields: list[str] | None) -> dict:
    params = {"accessions": ",".join(chunk), "format": fmt}
    if fields and fmt != "fasta":
        params["fields"] = ",".join(fields)
    return params


def uniprot_records(ids: list[str], fmt: str, fields: list[str] | None = None,
                    refresh: bool = False) -> tuple[str, dict]:
    """Records for an accession list via /uniprotkb/accessions, merged into ONE store file.

    Identity = (sorted unique accessions, format, fields, UniProt release), so a repeat call
    within the same release is a cache hit and a new release re-fetches."""
    uniq = sorted(set(ids))
    if not uniq:
        _fail("no accessions to fetch")
    rel = uniprot_release()
    identity = {"slug": f"uniprotkb-accessions-{fmt}", "accessions": uniq,
                "fields": fields or [], "release": rel["release"]}
    out = store_payload_path("uniprot-records", identity, EXTS[fmt])
    chunks = chunk_ids(uniq)
    first_url = f"{UNIPROT}/uniprotkb/accessions?" + urllib.parse.urlencode(
        _fetch_params(chunks[0], fmt, fields))
    if sidecar_match(out) and not refresh:
        return out, {"cache": "hit", "chunks": len(chunks), "urls": [], "release": rel,
                     "records": None, "missing": 0, "limited": False, "first_url": first_url}

    rate = RateLimiter(1.0)
    tmp = out + ".part"
    parts: list[str] = []
    urls: list[str] = []
    records = 0
    missing = 0
    limited = False
    try:
        for i, chunk in enumerate(chunks):
            rate.wait()
            params = _fetch_params(chunk, fmt, fields)
            url = f"{UNIPROT}/uniprotkb/accessions"
            urls.append(url + "?" + urllib.parse.urlencode(params))
            part = f"{tmp}.chunk{i}"
            if fmt == "json":
                stats = _write_json(url, params, part, total_semantics="requested")
            else:
                stats = _stream_text(url, params, part, fmt, total_semantics="requested")
            _release_guard(stats, rel, url)
            records += stats["records"]
            missing += stats["missing"]
            limited = limited or stats["limited"]
            parts.append(part)
        os.makedirs(os.path.dirname(os.path.abspath(tmp)), exist_ok=True)
        if fmt == "json":
            merged: list = []
            for part in parts:
                with open(part, encoding="utf-8") as fh:
                    merged.extend(json.load(fh)["results"])
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"results": merged}, fh)
        else:
            with open(tmp, "wb") as fh:
                for i, part in enumerate(parts):
                    with open(part, "rb") as p:
                        data = p.read()
                    if fmt == "tsv" and i > 0:
                        data = data.split(b"\n", 1)[1]  # drop the repeated TSV header
                    fh.write(data)
                    if data and not data.endswith(b"\n"):
                        fh.write(b"\n")
        os.replace(tmp, out)
        sidecar_write(out)
    finally:
        for part in parts + [tmp, *(p + ".part" for p in parts)]:
            if os.path.exists(part):
                os.remove(part)
    return out, {"cache": "miss", "chunks": len(chunks), "urls": urls, "release": rel,
                 "records": records, "missing": missing, "limited": limited,
                 "first_url": first_url}


def uniprot_search(query: str, fmt: str, fields: list[str] | None, limit: int | None,
                   yes_large: bool, refresh: bool = False) -> tuple[str, dict]:
    """Streamed query results; --limit stops the read (stream ignores the `size` param)."""
    if limit is not None and limit > HARD_LIMIT and not yes_large:
        _fail(f"--limit {limit} exceeds the {HARD_LIMIT} guard; narrow the query or pass "
              f"--yes-large")
    rel = uniprot_release()
    identity = {"slug": f"uniprotkb-stream-{fmt}", "query": query, "fields": fields or [],
                "limit": limit, "release": rel["release"]}
    out = store_payload_path("uniprot-records", identity, EXTS[fmt])
    url = f"{UNIPROT}/uniprotkb/stream"
    params = {"query": query, "format": fmt}
    if fields and fmt != "fasta":
        params["fields"] = ",".join(fields)
    if sidecar_match(out) and not refresh:
        return out, {"cache": "hit", "url": url, "release": rel, "records": None,
                     "limited": False}
    if fmt == "json":
        stats = _write_json(url, params, out, limit=limit, total_semantics="entities")
    else:
        stats = _stream_text(url, params, out, fmt, limit=limit, total_semantics="entities")
    _release_guard(stats, rel, url)
    sidecar_write(out)
    return out, {"cache": "miss", "url": url, "release": rel, "records": stats["records"],
                 "limited": stats["limited"]}


def uniprot_proteome(upid: str, fmt: str, refresh: bool = False) -> tuple[str, dict]:
    """Proteome sequences via the documented stream query `proteome:<UPID>`."""
    if not re.fullmatch(r"UP\d{9}", upid):
        _fail(f"'{upid}' is not a proteome UPID (UP + 9 digits, e.g. UP000005640)")
    rel = uniprot_release()
    query = f"proteome:{upid}"
    identity = {"slug": f"uniprotkb-proteome-{upid}-{fmt}", "query": query,
                "release": rel["release"]}
    out = store_payload_path("uniprot-records", identity, EXTS[fmt])
    url = f"{UNIPROT}/uniprotkb/stream"
    params = {"query": query, "format": fmt}
    if sidecar_match(out) and not refresh:
        return out, {"cache": "hit", "url": url, "release": rel, "records": None,
                     "limited": False}
    stats = _stream_text(url, params, out, fmt, total_semantics="entities")
    _release_guard(stats, rel, url)
    sidecar_write(out)
    return out, {"cache": "miss", "url": url, "release": rel, "records": stats["records"],
                 "limited": stats["limited"]}


# ------------------------------- ID mapping ---------------------------------

def biomart_map(ids: list[str], from_attr: str, to_attr: str, dataset_name: str, outdir: str, refresh: bool = False):
    from pybiomart import Dataset

    ds = Dataset(name=dataset_name, host="http://www.ensembl.org")
    table = ds.query(attributes=[from_attr, to_attr], filters={from_attr: ids})
    identity = {"slug": f"biomart_{from_attr}_to_{to_attr}_{dataset_name}",
                "ids": sorted(set(ids)), "ids_n": len(ids)}
    out = store_payload_path("id-mapping", identity, "tsv")
    hit = sidecar_match(out) and not refresh
    if not hit:
        table.to_csv(out, sep="\t", index=False)
        sidecar_write(out)
    return out, table


def uniprot_async(ids: list[str], from_db: str, to_db: str, outdir: str, refresh: bool = False):
    """UniProt's post-2022 async ID-mapping endpoints; poll the job URL until done.

    Shared-store fast path: identical (from, to, sorted-ids) requests already sidecar-verified
    in the store skip the job submission entirely."""
    identity = {"slug": f"uniprot_{from_db}_to_{to_db}", "ids": sorted(set(ids)), "ids_n": len(ids)}
    cached_path = store_payload_path("id-mapping", identity, "tsv")
    if sidecar_match(cached_path) and not refresh:
        return cached_path, "cache"
    url = "https://rest.uniprot.org/idmapping/run"
    rate = RateLimiter(1.1)
    rate.wait()
    identity = {"slug": f"uniprot_{from_db}_to_{to_db}", "ids": sorted(set(ids)), "ids_n": len(ids)}
    resp = requests.post(url, headers=HEADERS, json={"ids": ",".join(ids), "from": from_db, "to": to_db}, timeout=(15, 60))
    resp.raise_for_status()
    job_id = resp.json().get("jobId", "")
    poll = f"https://rest.uniprot.org/idmapping/status/{job_id}"
    while True:
        rate.wait()
        status = requests.get(poll, headers=HEADERS, timeout=(15, 60)).json()
        if status.get("jobStatus") == "COMPLETED":
            break
        if status.get("jobStatus") in ("FAILED", "ERROR"):
            raise SystemExit(f"idmapping failed: {status}")
        time.sleep(3)
    rate.wait()
    dl = requests.get(f"https://rest.uniprot.org/idmapping/uniprotkb/results/stream/{job_id}",
                      headers=HEADERS, timeout=(15, 600))
    dl.raise_for_status()
    stamp = now_utc().replace(":", "").replace("-", "")
    out = store_payload_path("id-mapping", identity, "tsv")
    hit = sidecar_match(out) and not refresh
    if not hit:
        with open(out, "w") as fh:
            fh.write(dl.text)
        sidecar_write(out)
    return out, job_id


# ----------------------------------- CLI -----------------------------------

def _fields_arg(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    fields = [f.strip() for f in raw.split(",") if f.strip()]
    if not fields:
        _fail("--fields was given but lists no field names")
    return fields


def cmd_uniprot_fetch(args) -> int:
    if args.fields and args.format == "fasta":
        _fail("--fields applies to tsv/json only (FASTA carries the whole record header)")
    ids = read_ids(args.ids_file)
    out, extra = uniprot_records(ids, args.format, _fields_arg(args.fields), args.refresh)
    row = {"accession": f"{len(set(ids))} accessions", "source": "uniprotkb-accessions",
           "url": extra["first_url"], "path": out, "tool": _tool_tag(extra["release"]),
           "format": args.format, "cache": extra["cache"]}
    mpath = manifest_append(args.outdir, [row], row["tool"])
    print(json.dumps({k: extra[k] for k in ("cache", "chunks", "records", "missing")}
                     | {"release": extra["release"], "release_date": extra["release"]["release_date"],
                        "license": LICENCE_NOTE}, sort_keys=True))
    print(mpath)
    return 0


def cmd_uniprot_search(args) -> int:
    if args.fields and args.format == "fasta":
        _fail("--fields applies to tsv/json only (FASTA carries the whole record header)")
    if args.limit and args.limit < 0:
        _fail("--limit must be >= 0 (0 means no client-side limit)")
    if args.limit == 0 and not args.yes_large:
        _fail("--limit 0 means 'everything' and needs --yes-large")
    limit = args.limit or None
    out, extra = uniprot_search(args.query, args.format, _fields_arg(args.fields), limit,
                                args.yes_large, args.refresh)
    row = {"accession": f"query:{' '.join(args.query.split())}", "source": "uniprotkb-stream",
           "url": extra["url"] + "?" + urllib.parse.urlencode(
               {"query": args.query, "format": args.format}), "path": out,
           "tool": _tool_tag(extra["release"]), "format": args.format, "cache": extra["cache"]}
    mpath = manifest_append(args.outdir, [row], row["tool"])
    print(json.dumps({"cache": extra["cache"], "records": extra["records"],
                      "limited": extra["limited"], "limit": limit,
                      "release": extra["release"]["release"], "license": LICENCE_NOTE},
                     sort_keys=True))
    print(mpath)
    return 0


def cmd_uniprot_proteome(args) -> int:
    out, extra = uniprot_proteome(args.upid, args.format, args.refresh)
    row = {"accession": args.upid, "source": "uniprotkb-stream-proteome",
           "url": extra["url"] + "?" + urllib.parse.urlencode(
               {"query": f"proteome:{args.upid}", "format": args.format}),
           "path": out, "tool": _tool_tag(extra["release"]), "format": args.format,
           "cache": extra["cache"]}
    mpath = manifest_append(args.outdir, [row], row["tool"])
    print(json.dumps({"cache": extra["cache"], "records": extra["records"],
                      "release": extra["release"]["release"], "license": LICENCE_NOTE},
                     sort_keys=True))
    print(mpath)
    return 0


def cmd_biomart(args) -> int:
    ids = read_ids(args.ids_file)
    out, table = biomart_map(ids, args.from_attr, args.to_attr, args.dataset, args.outdir, args.refresh)
    cache = "hit" if sidecar_match(out) and not args.refresh else "miss"
    rows = [{"accession": f"{len(ids)} ids", "source": "pybiomart-web", "url": "-",
             "path": out, "tool": TOOL, "format": "tsv", "cache": cache}]
    mpath = manifest_append(args.outdir, rows, TOOL)
    print(json.dumps({"n_ids": len(ids), "n_rows": len(table), "cache": cache}, sort_keys=True))
    print(mpath)
    return 0


def cmd_uniprot_map(args) -> int:
    ids = read_ids(args.ids_file)
    out, job_id = uniprot_async(ids, args.from_attr, args.to_attr, args.outdir, args.refresh)
    cache = "hit" if sidecar_match(out) and not args.refresh else "miss"
    rows = [{"accession": f"{len(ids)} ids", "source": "uniprot-idmapping-async",
             "url": f"https://rest.uniprot.org/idmapping/run/jobId={job_id}",
             "path": out, "tool": TOOL, "format": "tsv", "cache": cache}]
    mpath = manifest_append(args.outdir, rows, TOOL)
    print(json.dumps({"n_ids": len(ids), "job_id": job_id, "cache": cache}, sort_keys=True))
    print(mpath)
    return 0


def main(argv: list[str] | None = None) -> int:
    common = common_parser()
    ap = argparse.ArgumentParser(
        description="ID mapping and UniProtKB record retrieval under the manifest.tsv contract",
        parents=[common],
        epilog=f"{LICENCE_NOTE}. UniProt data is freely usable with attribution; no licence "
               f"flag is required (gating is reserved for non-commercial licences).")
    # subparser copies must not re-set defaults, or they clobber flags given BEFORE the subcommand
    subcommon = common_parser()
    for act in subcommon._actions:
        act.default = argparse.SUPPRESS
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("biomart", parents=[subcommon], help="bulk ID mapping via BioMart")
    b.add_argument("--ids-file", required=True)
    b.add_argument("--from", dest="from_attr", default="ensembl_gene_id")
    b.add_argument("--to", dest="to_attr", default="hgnc_symbol")
    b.add_argument("--dataset", default="hsapiens_gene_ensembl")
    b.set_defaults(func=cmd_biomart)

    m = sub.add_parser("uniprot", parents=[subcommon], help="UniProt async ID mapping (job endpoint)")
    m.add_argument("--ids-file", required=True)
    m.add_argument("--from", dest="from_attr", default="Ensembl")
    m.add_argument("--to", dest="to_attr", default="UniProtKB")
    m.set_defaults(func=cmd_uniprot_map)

    f = sub.add_parser("uniprot-fetch", parents=[subcommon],
                       help="records for an accession list via /uniprotkb/accessions")
    f.add_argument("--ids-file", required=True, help="one accession per line")
    f.add_argument("--format", required=True, choices=["fasta", "tsv", "json"])
    f.add_argument("--fields", help="comma-separated UniProtKB return columns (tsv/json)")
    f.set_defaults(func=cmd_uniprot_fetch)

    s = sub.add_parser("uniprot-search", parents=[subcommon],
                       help="query results via /uniprotkb/stream")
    s.add_argument("--query", required=True, help="UniProt query syntax, e.g. 'gene:BRCA1 AND reviewed:true'")
    s.add_argument("--format", required=True, choices=["fasta", "tsv", "json"])
    s.add_argument("--fields", help="comma-separated UniProtKB return columns (tsv/json)")
    s.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                   help=f"max records (default {DEFAULT_LIMIT}; 0 = no client-side limit)")
    s.add_argument("--yes-large", action="store_true",
                   help=f"allow --limit above the {HARD_LIMIT} guard")
    s.set_defaults(func=cmd_uniprot_search)

    p = sub.add_parser("uniprot-proteome", parents=[subcommon],
                       help="proteome sequences via /uniprotkb/stream?query=proteome:<UPID>")
    p.add_argument("--upid", required=True, help="proteome identifier, e.g. UP000005640")
    p.add_argument("--format", required=True, choices=["fasta", "tsv"])
    p.set_defaults(func=cmd_uniprot_proteome)

    args = ap.parse_args(argv)
    args.outdir = args.outdir.rstrip("/") or "./work/database-access"
    os.makedirs(args.outdir, exist_ok=True)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
