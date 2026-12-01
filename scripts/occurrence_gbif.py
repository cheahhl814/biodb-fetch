#!/usr/bin/env python3
"""GBIF occurrence retrieval under the manifest.tsv contract (the terrestrial/global
complement to scripts/occurrence_marine.py, which covers OBIS).

API: api.gbif.org/v1 (https://techdocs.gbif.org/en/openapi/,
https://techdocs.gbif.org/en/data-use/api-downloads). Documented limits live-verified
2026-12-02 with tiny public calls:

  * /occurrence/search  limit is capped at 300 ("Using too high a value will be overwritten
    with the maximum threshold, which is 300 for this service"); the maximum offset is
    100,000 (live: offset=100000&limit=1 -> 200 with an empty page; offset=100000&limit=2 ->
    HTTP 400 "Max offset of 100001 exceeded: 100000 + 2"). Pages here are therefore 300
    records and the request window must stay inside the first 100,000 records — this script
    caps --limit at 10,000 and refuses any offset+limit past the ceiling.
  * /occurrence/count   accepts taxonKey/datasetKey/country/year/basisOfRecord/issue/
    publishingCountry/isGeoreferenced/protocol/typeStatus — NOT scientificName, q or geometry
    (HTTP 400 "Invalid parameter name"). So a name is resolved to a GBIF backbone taxonKey via
    /species/match, and a --wkt count falls back to /occurrence/search?limit=0 (which returns
    `count` and no results) — the response says which endpoint answered.
  * /occurrence/download/request  POST + HTTP Basic auth, returns the download key as plain
    text; /occurrence/download/{key} reports status/doi/totalRecords/downloadLink. The zip is
    fetched from downloadLink (public once the download exists) and verified as a zip.

Licence: GBIF occurrence records are licensed PER RECORD as CC0 1.0, CC BY 4.0 or CC BY-NC 4.0
(the `license` field of every record). CC BY-NC rows may be present in any result set, so
consumers must filter on the license column; `download` requires --i-accept-license (same gate
style as marker_refs.py) because a bulk archive inevitably contains CC BY-NC rows.

Credentials: GBIF_USER / GBIF_PASSWORD / GBIF_EMAIL are read from the ENVIRONMENT ONLY for
`download` — never accepted as CLI arguments, never written to the store, the manifest, logs or
error messages. They are checked before any network call.

Subcommands:
  search   --scientific-name|--taxon-key|--dataset-key [--country] [--year A,B] [--wkt POLYGON]
           [--basis-of-record] [--limit 300] [--offset 0]      -> JSON lines (one record per line)
  count    same filters                                      -> /occurrence/count (tiny, no store payload)
  download same filters --format simple_csv|dwca [--timeout 3600] [--i-accept-license]
           -> POST the predicate, poll, fetch the zip; key+DOI in the manifest
  resume   --key <downloadKey> [--timeout 3600]              -> poll+fetch an existing download
"""
from __future__ import annotations

import argparse
import datetime
import email.utils
import json
import os
import re
import sys
import time
import urllib.parse

import requests

from dbaccess_common import (HEADERS, RateLimiter, common_parser, manifest_append, now_utc,
                             sidecar_match, sidecar_write, store_payload_path)

TOOL = "dbaccess-occurrence_gbif 1.0.0"
GBIF = "https://api.gbif.org/v1"
DOMAIN = "occurrence-gbif"
GBIF_HEADERS = {**HEADERS, "Accept": "application/json"}

PAGE_MAX = 300          # documented per-request cap ("overwritten with the maximum threshold, which is 300")
OFFSET_MAX = 100_000    # documented maximum offset for /occurrence/search
DEFAULT_LIMIT = 300
HARD_LIMIT = 10_000     # this script's cap: 33 pages of 300, well inside the offset ceiling
RETRIES = 4             # bounded retries per request (429/network), so 5 attempts
DOWNLOAD_FORMATS = {"simple_csv": "SIMPLE_CSV", "simple-csv": "SIMPLE_CSV", "dwca": "DWCA"}
DOWNLOAD_STATUS_FAILED = {"FAILED", "KILLED", "CANCELLED", "FILE_ERASED"}
CRED_VARS = ("GBIF_USER", "GBIF_PASSWORD", "GBIF_EMAIL")
KEY_RE = re.compile(r"\d{3,10}-\d{10,20}")

LICENSE_NOTE = ("GBIF records are licensed per record: CC0 1.0, CC BY 4.0 or CC BY-NC 4.0 "
                "(the 'license' field of every row). CC BY-NC rows may be present in any result "
                "set and are non-commercial only — filter on the license column downstream.")
KNOWN_LICENSE = {
    "gbif": ("per-record CC0 1.0 / CC BY 4.0 / CC BY-NC 4.0 — CC BY-NC rows are non-commercial "
             "only and may be present in any result set; filter on the 'license' column"),
}


# ------------------------------- small helpers -------------------------------

def _fail(msg: str):
    raise SystemExit(f"gbif: {msg}")


def _snippet(body: bytes, limit: int = 200) -> str:
    return body[:limit].decode("utf-8", "replace").replace("\n", " ").strip()


def _header(resp, name: str) -> str:
    for key, value in (resp.headers or {}).items():
        if key.lower() == name.lower():
            return str(value).strip()
    return ""


def _session() -> requests.Session:
    """One requests.Session per command; tests patch this module's requests.Session."""
    return requests.Session()


def _split(value: str) -> list[str]:
    return [v.strip() for v in str(value).split(",") if v.strip()]


def _retry_after_seconds(resp) -> float | None:
    """Retry-After is either delta-seconds or an HTTP-date; either way honour it (capped)."""
    raw = _header(resp, "Retry-After")
    if not raw:
        return None
    if raw.isdigit():
        return min(float(raw), 120.0)
    try:
        when = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    delta = (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    return min(max(delta, 0.0), 120.0)


def require_license(args, key: str) -> None:
    """Same gate as marker_refs.require_license (that dict is module-private there)."""
    if key in KNOWN_LICENSE and not getattr(args, "i_accept_license", False):
        _fail(f"License gate: {key} is {KNOWN_LICENSE[key]}. "
              f"Re-run with --i-accept-license after reading the terms.")


def _meta_path(dest: str) -> str:
    return dest + ".meta.json"


def _write_meta(dest: str, meta: dict) -> None:
    """Store-identity sidecar: the download key/DOI/total for a content-addressed payload."""
    with open(_meta_path(dest) + ".part", "w", encoding="utf-8") as fh:
        json.dump(meta, fh, sort_keys=True, indent=1)
    os.replace(_meta_path(dest) + ".part", _meta_path(dest))


def _read_meta(dest: str) -> dict:
    try:
        with open(_meta_path(dest), encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------------------------------- HTTP ------------------------------------

def _get_body(session, url: str, params: dict, what: str, rate=None,
              retries: int = RETRIES) -> tuple[object, bytes]:
    """GET with bounded retries; 429 honours Retry-After then backs off exponentially.

    Everything else fails loudly and immediately: non-200, HTML bodies, short bodies are
    reported with a body snippet — never with request credentials (GETs carry none)."""
    last = "no attempt made"
    for attempt in range(retries + 1):
        if rate is not None:
            rate.wait()
        try:
            resp = session.get(url, params=dict(params or {}), headers=GBIF_HEADERS,
                               timeout=(15, 120))
        except requests.RequestException as err:
            last = f"network error: {err}"
            if attempt >= retries:
                break
            time.sleep(min(2.0 ** attempt, 60.0))
            continue
        body = resp.content or b""
        if resp.status_code == 429:
            wait = _retry_after_seconds(resp)
            last = f"HTTP 429 rate limited (Retry-After {wait if wait is not None else 'absent'})"
            if attempt >= retries:
                break
            time.sleep(wait if wait is not None else min(2.0 ** attempt, 60.0))
            continue
        ctype = _header(resp, "Content-Type").lower()
        if resp.status_code != 200:
            _fail(f"GBIF {what} returned HTTP {resp.status_code} from {url}: {_snippet(body)}")
        if "html" in ctype or body.lstrip()[:1] == b"<":
            _fail(f"GBIF {what} returned an HTML page from {url} (not a GBIF payload): "
                  f"{_snippet(body)}")
        if not body.strip():
            _fail(f"GBIF {what} returned an empty body from {url}")
        return resp, body
    _fail(f"GBIF {what} failed after {retries + 1} attempts ({last}) from {url}")


def _get_json(session, url: str, params: dict, what: str, rate=None) -> dict:
    _, body = _get_body(session, url, params, what, rate)
    try:
        doc = json.loads(body)
    except json.JSONDecodeError as err:
        _fail(f"GBIF {what} returned unparseable JSON from {url}: {err}: {_snippet(body)}")
    if not isinstance(doc, dict):
        _fail(f"GBIF {what} returned unexpected JSON ({type(doc).__name__}) from {url}: "
              f"{_snippet(body)}")
    return doc


# -------------------------------- selectors ---------------------------------

def _selector(args) -> tuple[str, str]:
    """(kind, value) of the one primary selector the CLI makes mutually exclusive."""
    if getattr(args, "scientific_name", None):
        return "scientificName", str(args.scientific_name).strip()
    if getattr(args, "taxon_key", None):
        return "taxonKey", str(args.taxon_key)
    if getattr(args, "dataset_key", None):
        return "datasetKey", str(args.dataset_key).strip()
    _fail("pass exactly one of --scientific-name, --taxon-key or --dataset-key")


def _resolve_taxon(session, rate, name: str) -> dict:
    """Name -> GBIF backbone taxonKey (/species/match). Needed by count and download:
    /occurrence/count has no scientificName parameter and download predicates use TAXON_KEY."""
    doc = _get_json(session, f"{GBIF}/species/match", {"name": name}, "species match", rate)
    key = doc.get("usageKey")
    if not key:
        _fail(f"GBIF backbone could not resolve {name!r} (matchType="
              f"{doc.get('matchType')!r}); pass --taxon-key from https://www.gbif.org/species")
    return {"key": int(key), "scientificName": doc.get("scientificName"), "rank": doc.get("rank"),
            "matchType": doc.get("matchType"), "confidence": doc.get("confidence")}


def _search_params(args) -> tuple[dict, dict, str]:
    kind, value = _selector(args)
    params: dict = {kind: value}
    ident: dict = {kind: value}
    if args.country:
        countries = _split(args.country)
        params["country"] = countries  # repeatable parameter -> repeated query keys
        ident["country"] = countries
    if args.year:
        params["year"] = args.year.strip()
        ident["year"] = args.year.strip()
    if args.wkt:
        params["geometry"] = args.wkt
        ident["wkt"] = args.wkt
    if args.basis_of_record:
        records = _split(args.basis_of_record)
        params["basisOfRecord"] = records
        ident["basisOfRecord"] = records
    slug = f"{kind}_{re.sub(r'[^A-Za-z0-9]+', '_', value)[:40]}"
    return params, ident, slug


# --------------------------------- search -----------------------------------

def gbif_search(args) -> tuple[str, dict]:
    """Page /occurrence/search in <=300-record pages into ONE JSON-lines store file."""
    limit, offset = int(args.limit), int(args.offset)
    if limit < 1:
        _fail("--limit must be >= 1")
    if limit > HARD_LIMIT:
        _fail(f"--limit {limit} exceeds this script's {HARD_LIMIT}-record cap; /occurrence/search "
              f"pages at 300 and stops at offset {OFFSET_MAX}. Use the 'download' subcommand for "
              f"the full predicate, or split by --year/--wkt.")
    if offset < 0:
        _fail("--offset must be >= 0")
    if offset + limit > OFFSET_MAX:
        _fail(f"deep paging refused: --offset {offset} + --limit {limit} = {offset + limit} is "
              f"past the documented ceiling ({OFFSET_MAX} records); /occurrence/search caps the "
              f"offset at 100,000 and returns HTTP 400 beyond it. Split by --year or --wkt tile, "
              f"or use the 'download' subcommand.")

    params, ident, slug = _search_params(args)
    identity = {**ident, "limit": limit, "offset": offset}
    dest = store_payload_path(DOMAIN, {"slug": slug, "api": "occurrence/search", **identity}, "jsonl")
    if sidecar_match(dest) and not args.refresh:
        meta = _read_meta(dest)
        return dest, {"cache": "hit", "records": meta.get("n_records"), "count": meta.get("count"),
                      "pages": meta.get("pages"), "url": meta.get("url") or "-"}

    session, rate = _session(), RateLimiter(0.25)
    total = None
    pages = 0
    written = 0
    cursor = offset
    remaining = limit
    first_url = f"{GBIF}/occurrence/search"
    record_url = first_url + "?" + urllib.parse.urlencode(
        {**params, "limit": min(PAGE_MAX, limit), "offset": offset}, doseq=True)
    tmp = dest + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(tmp)), exist_ok=True)
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            while remaining > 0:
                size = min(PAGE_MAX, remaining)
                page_params = {**params, "limit": size, "offset": cursor}
                doc = _get_json(session, first_url, page_params,
                                f"occurrence/search (offset {cursor})", rate)
                results = doc.get("results") or []
                if total is None:
                    total = doc.get("count")
                if pages == 0 and not results:
                    _fail(f"no records for this query (count={total}); widen the filters — name, "
                          f"country, year, WKT — and retry")
                if not results:
                    break
                for record in results:
                    record.setdefault("license", "-")  # per-record licence, never dropped
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += len(results)
                cursor += len(results)
                remaining -= len(results)
                pages += 1
                if doc.get("endOfRecords") or len(results) < size:
                    break
        if written == 0:
            _fail(f"no records for this query (count={total})")
        os.replace(tmp, dest)
        sidecar_write(dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

    meta = {"slug": slug, "n_records": written, "count": total, "pages": pages,
            "offset": offset, "limit": limit, "url": record_url, "retrieved": now_utc()}
    _write_meta(dest, meta)
    return dest, {"cache": "miss", "records": written, "count": total, "pages": pages,
                  "url": record_url}


# ---------------------------------- count -----------------------------------

def _count_direct(session, rate, filters: dict) -> int:
    """One tiny /occurrence/count call; the body is a bare integer."""
    _, body = _get_body(session, f"{GBIF}/occurrence/count", filters, "occurrence/count", rate)
    text = body.decode("utf-8", "replace").strip()
    if not re.fullmatch(r"\d+", text):
        _fail(f"GBIF occurrence/count returned a non-integer body: {text[:120]}")
    return int(text)


def gbif_count(args) -> tuple[int, dict]:
    """Tiny count. /occurrence/count where it accepts the filters, else search's count."""
    session, rate = _session(), RateLimiter(0.25)
    filters: dict = {}
    resolved = None
    if getattr(args, "scientific_name", None):
        resolved = _resolve_taxon(session, rate, args.scientific_name)
        filters["taxonKey"] = resolved["key"]
    elif getattr(args, "taxon_key", None):
        filters["taxonKey"] = args.taxon_key
    if getattr(args, "dataset_key", None):
        filters["datasetKey"] = args.dataset_key
    if args.year:
        filters["year"] = args.year.strip()
    if args.basis_of_record:
        filters["basisOfRecord"] = ",".join(_split(args.basis_of_record))
    countries = _split(args.country) if args.country else []
    per_country: dict = {}

    if args.wkt:
        # /occurrence/count has no geometry parameter (HTTP 400 "Invalid parameter name");
        # /occurrence/search?limit=0 is the documented, tiny way to count a polygon.
        endpoint = "search"
        params = {**filters, "geometry": args.wkt, "limit": 0}
        if countries:
            params["country"] = countries  # repeated params OR in /occurrence/search
        doc = _get_json(session, f"{GBIF}/occurrence/search", params, "count (search)", rate)
        total = doc.get("count")
        url = f"{GBIF}/occurrence/search"
    elif len(countries) > 1:
        # /occurrence/count silently ignores repeated country params (live: ?country=AU&country=NZ
        # returns AU's count) and rejects a comma list, so OR semantics needs one call per country.
        endpoint = "count"
        for code in countries:
            per_country[code] = _count_direct(session, rate, {**filters, "country": code})
        total = sum(per_country.values())
        url = f"{GBIF}/occurrence/count"
    else:
        endpoint = "count"
        if countries:
            filters["country"] = countries[0]
        total = _count_direct(session, rate, filters)
        url = f"{GBIF}/occurrence/count"
    if total is None:
        _fail(f"GBIF {endpoint} returned no count for this query")
    return int(total), {"endpoint": endpoint, "filters": filters, "url": url,
                        "per_country": per_country, "resolved": resolved}


# --------------------------------- download ---------------------------------

def gbif_creds() -> tuple[str, str, str]:
    """GBIF_USER/GBIF_PASSWORD/GBIF_EMAIL from the environment; never from argv, never stored."""
    missing = [name for name in CRED_VARS if not os.environ.get(name, "").strip()]
    if missing:
        _fail("GBIF download needs credentials from the environment; missing "
              + ", ".join(missing) + ". Export all three — GBIF_USER, GBIF_PASSWORD, "
              "GBIF_EMAIL — and re-run (credentials are never accepted as CLI arguments and "
              "are never written to the store, manifest or logs).")
    return (os.environ["GBIF_USER"].strip(), os.environ["GBIF_PASSWORD"],
            os.environ["GBIF_EMAIL"].strip())


def _download_format(raw: str) -> str:
    fmt = DOWNLOAD_FORMATS.get(str(raw or "").strip().lower())
    if not fmt:
        _fail(f"--format must be one of {sorted(set(DOWNLOAD_FORMATS.values()))} "
              f"(got {raw!r}); SIMPLE_CSV and DWCA both arrive as a zip")
    return fmt


def _predicate(args, resolved: dict | None) -> tuple[dict, str]:
    """Same filters as search, as a download predicate (UPPER_CASE_WITH_UNDERSCORES keys)."""
    preds: list[dict] = []
    kind, value = _selector(args)
    if resolved is not None:
        preds.append({"type": "equals", "key": "TAXON_KEY", "value": str(resolved["key"])})
    elif kind == "taxonKey":
        preds.append({"type": "equals", "key": "TAXON_KEY", "value": str(value)})
    elif kind == "datasetKey":
        preds.append({"type": "equals", "key": "DATASET_KEY", "value": str(value)})
    if args.country:
        countries = _split(args.country)
        preds.append({"type": "equals", "key": "COUNTRY", "value": countries[0]}
                     if len(countries) == 1 else
                     {"type": "in", "key": "COUNTRY", "values": countries})
    if args.year:
        years = _split(args.year)
        if not all(re.fullmatch(r"\d{4}", y) for y in years):
            _fail(f"--year values must be 4-digit years (got {args.year!r}); a 1-2 digit year "
                  f"means AD 98 — always pass full years")
        if len(years) == 1:
            preds.append({"type": "equals", "key": "YEAR", "value": years[0]})
        elif len(years) == 2:
            # /occurrence/search treats "A,B" as an inclusive range; mirror that in predicates
            preds.extend([
                {"type": "greaterThanOrEquals", "key": "YEAR", "value": years[0]},
                {"type": "lessThanOrEquals", "key": "YEAR", "value": years[1]},
            ])
        else:
            preds.append({"type": "in", "key": "YEAR", "values": years})
    if args.wkt:
        preds.append({"type": "within", "geometry": args.wkt})
    if args.basis_of_record:
        values = _split(args.basis_of_record)
        preds.append({"type": "equals", "key": "BASIS_OF_RECORD", "value": values[0]}
                     if len(values) == 1 else
                     {"type": "in", "key": "BASIS_OF_RECORD", "values": values})
    if not preds:
        _fail("no filters to build a download predicate from")
    return (preds[0] if len(preds) == 1 else {"type": "and", "predicates": preds}), kind


def _submit_download(session, rate, user: str, password: str, email_addr: str, predicate: dict,
                     fmt: str, description: str) -> str:
    """POST the predicate; GBIF answers with the download key as plain text."""
    body = {"creator": user, "notificationAddresses": [email_addr], "sendNotification": True,
            "format": fmt, "description": description,
            "predicate": predicate}
    # echoed request is sanitised: creator / notification addresses (credentials) are dropped
    print("gbif: request " + json.dumps({"format": fmt, "predicate": predicate},
                                        sort_keys=True), file=sys.stderr)
    rate.wait()
    try:
        resp = session.post(f"{GBIF}/occurrence/download/request", json=body,
                            auth=(user, password), headers=GBIF_HEADERS, timeout=(15, 120))
    except requests.RequestException as err:
        _fail(f"GBIF download request failed before a key was issued: {err}")
    text = (resp.text or "").strip()
    if resp.status_code not in (200, 201):
        _fail(f"GBIF download request rejected: HTTP {resp.status_code}: "
              f"{text[:200] or '<empty body>'} (check GBIF_USER/GBIF_PASSWORD; credentials are "
              f"read from the environment only)")
    if not KEY_RE.fullmatch(text):
        _fail(f"GBIF download request returned an unexpected reply ({text[:80]!r}) instead of a "
              f"download key")
    return text


def _poll_download(session, key: str, timeout: float, rate) -> dict:
    """Poll /occurrence/download/{key} with backoff until SUCCEEDED/FAILED/KILLED or timeout."""
    deadline = time.monotonic() + float(timeout)
    delay = 5.0
    status = "UNKNOWN"
    while True:
        doc = _get_json(session, f"{GBIF}/occurrence/download/{key}", {},
                        f"download status {key}", rate)
        status = str(doc.get("status") or "")
        if status == "SUCCEEDED":
            if not doc.get("downloadLink"):
                _fail(f"GBIF download {key} reports SUCCEEDED without a downloadLink")
            return doc
        if status in DOWNLOAD_STATUS_FAILED:
            _fail(f"GBIF download {key} ended {status}: "
                  f"{doc.get('error') or doc.get('request', {}).get('description') or 'no reason given'}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _fail(f"GBIF download {key} still {status} after {timeout}s — the job keeps running "
                  f"server-side; resume it with: python3 scripts/occurrence_gbif.py resume "
                  f"--key {key}")
        time.sleep(min(delay, remaining))
        delay = min(delay * 1.5, 60.0)


def _fetch_download_zip(session, info: dict, identity: dict, rate) -> str:
    """Stream the archive into the store and verify it really is a zip (not an error page)."""
    key = str(info.get("key") or "")
    url = info.get("downloadLink") or f"{GBIF}/occurrence/download/request/{key}.zip"
    dest = store_payload_path(DOMAIN, identity, "zip")
    rate.wait()
    try:
        resp = session.get(url, headers=GBIF_HEADERS, stream=True, timeout=(15, 600),
                           allow_redirects=True)
    except requests.RequestException as err:
        _fail(f"GBIF download {key}: fetching {url} failed: {err}")
    # resp.content would pull a multi-GB zip into memory; only touch the body on the error paths
    if resp.status_code != 200:
        _fail(f"GBIF download {key}: HTTP {resp.status_code} fetching {url}: {_snippet(resp.content or b'')}")
    if "html" in _header(resp, "Content-Type").lower():
        _fail(f"GBIF download {key}: HTML instead of an archive from {url}: {_snippet(resp.content or b'')}")
    tmp = dest + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(tmp)), exist_ok=True)
    magic = b""
    written = 0
    with open(tmp, "wb") as fh:
        for chunk in resp.iter_content(1 << 20):
            if not magic and chunk:
                magic = chunk[:4]
            fh.write(chunk)
            written += len(chunk)
    if written == 0:
        os.remove(tmp)
        _fail(f"GBIF download {key}: empty payload from {url}")
    if magic[:2] != b"PK":
        with open(tmp, "rb") as fh:
            head = fh.read(200)
        os.remove(tmp)
        _fail(f"GBIF download {key}: {url} did not return a zip archive (magic {magic!r}): "
              f"{_snippet(head)}")
    os.replace(tmp, dest)
    sidecar_write(dest)
    return dest


def _download_meta(key: str, info: dict, fmt: str, predicate: dict) -> dict:
    return {"key": key, "doi": info.get("doi") or "", "totalRecords": info.get("totalRecords"),
            "size": info.get("size"), "status": info.get("status"), "format": fmt,
            "predicate": predicate, "created": info.get("created"),
            "license": info.get("license") or "", "retrieved": now_utc()}


def _download_row(dest: str, meta: dict, cache: str) -> dict:
    key = str(meta.get("key") or "")
    doi = str(meta.get("doi") or "")
    url = f"https://doi.org/{doi}" if doi else f"https://www.gbif.org/occurrence/download/{key}"
    tag = f"{TOOL} download-key={key}"
    if doi:
        tag += f" doi={doi}"
    if meta.get("totalRecords") is not None:
        tag += f" total-records={meta['totalRecords']}"
    return {"accession": f"gbif_download_{key}", "source": "gbif-occurrence-download",
            "url": url, "path": dest, "tool": tag, "format": "zip", "cache": cache}


def gbif_download(args) -> tuple[str, dict]:
    user, password, email_addr = gbif_creds()  # BEFORE any network call
    require_license(args, "gbif")
    fmt = _download_format(args.format)
    session, rate = _session(), RateLimiter(0.25)
    resolved = None
    if getattr(args, "scientific_name", None):
        resolved = _resolve_taxon(session, rate, args.scientific_name)
    predicate, _kind = _predicate(args, resolved)
    identity = {"slug": f"download_{fmt.lower()}", "predicate": predicate, "format": fmt}
    dest = store_payload_path(DOMAIN, identity, "zip")
    if sidecar_match(dest) and not args.refresh:
        meta = _read_meta(dest) or {"key": "", "doi": "", "predicate": predicate, "format": fmt}
        return dest, {**meta, "cache": "hit", "resolved": resolved}

    key = _submit_download(session, rate, user, password, email_addr, predicate, fmt,
                           args.description)
    info = _poll_download(session, key, args.timeout, rate)
    dest = _fetch_download_zip(session, info, identity, rate)
    meta = _download_meta(key, info, fmt, predicate)
    _write_meta(dest, meta)
    return dest, {**meta, "cache": "miss", "resolved": resolved}


def gbif_resume(args) -> tuple[str, dict]:
    """Poll+fetch an existing download; no credentials and no resubmission (status/zip are public)."""
    key = str(args.key).strip()
    if not KEY_RE.fullmatch(key):
        _fail(f"{key!r} is not a GBIF download key (format 0001005-130906152512535)")
    session, rate = _session(), RateLimiter(0.25)
    info = _poll_download(session, key, args.timeout, rate)
    request = info.get("request") or {}
    predicate = request.get("predicate")
    fmt = str(request.get("format") or "DWCA")
    if not isinstance(predicate, dict):
        _fail(f"GBIF download {key} has no predicate in its request; cannot key the store file")
    identity = {"slug": f"download_{fmt.lower()}", "predicate": predicate, "format": fmt}
    dest = store_payload_path(DOMAIN, identity, "zip")
    if sidecar_match(dest) and not args.refresh:
        return dest, {**(_read_meta(dest) or _download_meta(key, info, fmt, predicate)),
                      "cache": "hit", "resolved": None}
    dest = _fetch_download_zip(session, info, identity, rate)
    meta = _download_meta(key, info, fmt, predicate)
    _write_meta(dest, meta)
    return dest, {**meta, "cache": "miss", "resolved": None}


# ----------------------------------- CLI ------------------------------------

def _add_filters(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--scientific-name", help="scientific name (resolved via /species/match in count/download)")
    group.add_argument("--taxon-key", type=int, help="GBIF backbone taxon key")
    group.add_argument("--dataset-key", help="GBIF dataset key (UUID)")
    parser.add_argument("--country", help="ISO-3166-1 alpha-2 code(s), comma-separated")
    parser.add_argument("--year", help="4-digit year or an inclusive range as 'A,B'")
    parser.add_argument("--wkt", help="POLYGON/MULTIPOLYGON WKT, points anticlockwise")
    parser.add_argument("--basis-of-record", help="comma-separated vocabulary values, e.g. PRESERVED_SPECIMEN,OBSERVATION")


def cmd_search(args) -> int:
    dest, extra = gbif_search(args)
    kind, value = _selector(args)
    row = {"accession": f"gbif_occurrence:{value}", "source": "gbif-occurrence-search",
           "url": extra.get("url") or "-", "path": dest, "tool": TOOL, "format": "jsonl",
           "cache": extra["cache"]}
    mpath = manifest_append(args.outdir, [row], TOOL)
    print(json.dumps({"cache": extra["cache"], "records": extra.get("records"),
                      "count": extra.get("count"), "pages": extra.get("pages"),
                      "limit": args.limit, "offset": args.offset, "selector": kind,
                      "license": LICENSE_NOTE}, sort_keys=True))
    print(mpath)
    return 0


def cmd_count(args) -> int:
    total, extra = gbif_count(args)
    kind, value = _selector(args)
    row = {"accession": f"gbif_count:{value}", "source": "gbif-occurrence-count",
           "url": extra["url"], "path": "-", "tool": f"{TOOL} endpoint={extra['endpoint']}",
           "format": "txt"}
    mpath = manifest_append(args.outdir, [row], row["tool"])
    print(json.dumps({"count": total, "endpoint": extra["endpoint"],
                      "filters": extra["filters"], "per_country": extra["per_country"],
                      "resolved": extra["resolved"], "selector": kind,
                      "license": LICENSE_NOTE}, sort_keys=True))
    print(mpath)
    return 0


def cmd_download(args) -> int:
    dest, extra = gbif_download(args)
    row = _download_row(dest, extra, extra["cache"])
    mpath = manifest_append(args.outdir, [row], row["tool"])
    print(json.dumps({k: extra.get(k) for k in ("cache", "key", "doi", "totalRecords", "size",
                                                "status", "format", "resolved")}
                     | {"license": LICENSE_NOTE}, sort_keys=True))
    print(mpath)
    return 0


def cmd_resume(args) -> int:
    dest, extra = gbif_resume(args)
    row = _download_row(dest, extra, extra["cache"])
    mpath = manifest_append(args.outdir, [row], row["tool"])
    print(json.dumps({k: extra.get(k) for k in ("cache", "key", "doi", "totalRecords", "size",
                                                "status", "format")}
                     | {"license": LICENSE_NOTE}, sort_keys=True))
    print(mpath)
    return 0


def main(argv: list[str] | None = None) -> int:
    common = common_parser()
    ap = argparse.ArgumentParser(
        description="GBIF occurrence search/count/download under the manifest.tsv contract",
        parents=[common],
        epilog=f"{LICENSE_NOTE} Occurrence search and count need no credentials; 'download' reads "
               f"GBIF_USER/GBIF_PASSWORD/GBIF_EMAIL from the environment (never from argv).")
    # subparser copies must not re-set defaults, or they clobber flags given BEFORE the subcommand
    subcommon = common_parser()
    for act in subcommon._actions:
        act.default = argparse.SUPPRESS
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", parents=[subcommon],
                       help="/occurrence/search -> JSON lines (300-record pages)")
    _add_filters(s)
    s.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                   help=f"max records (default {DEFAULT_LIMIT}, cap {HARD_LIMIT})")
    s.add_argument("--offset", type=int, default=0,
                   help=f"start offset (default 0); offset+limit must stay <= {OFFSET_MAX}")
    s.set_defaults(func=cmd_search)

    c = sub.add_parser("count", parents=[subcommon], help="/occurrence/count (tiny, no payload)")
    _add_filters(c)
    c.set_defaults(func=cmd_count)

    d = sub.add_parser("download", parents=[subcommon],
                       help="POST a download predicate, poll it, fetch the archive")
    _add_filters(d)
    d.add_argument("--format", default="simple_csv", choices=["simple_csv", "dwca"],
                   help="SIMPLE_CSV (default) or DWCA; both arrive as a zip")
    d.add_argument("--timeout", type=float, default=3600.0,
                   help="poll timeout in seconds (default 3600); on timeout the key is printed for 'resume'")
    d.add_argument("--description", default="biodb-fetch occurrence_gbif download",
                   help="download description stored with the GBIF download")
    d.add_argument("--i-accept-license", action="store_true",
                   help="accept that GBIF records are per-record CC0/CC-BY/CC-BY-NC (CC BY-NC may be present)")
    d.set_defaults(func=cmd_download)

    r = sub.add_parser("resume", parents=[subcommon],
                       help="poll+fetch an existing download key without resubmitting")
    r.add_argument("--key", required=True, help="download key, e.g. 0001005-130906152512535")
    r.add_argument("--timeout", type=float, default=3600.0, help="poll timeout in seconds (default 3600)")
    r.set_defaults(func=cmd_resume)

    args = ap.parse_args(argv)
    args.outdir = args.outdir.rstrip("/") or "./work/database-access"
    os.makedirs(args.outdir, exist_ok=True)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
