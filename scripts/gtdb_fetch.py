#!/usr/bin/env python3
"""GTDB (Genome Taxonomy Database) release retrieval under the manifest.tsv contract.

Fetch-only: this module retrieves GTDB release payloads and records where they came from.
It does NOT parse, reconcile or taxonomically compare them — that is the consumer's job.

Source layout (verified live 2026-12-02 with HEAD/range requests, no bulk download):

  <base>/releases/                                  nginx autoindex: "latest/" + "release<NNN>/"
  <base>/releases/latest/VERSION.txt                "v232"          (VERSION, no suffix, on <= r202)
  <base>/releases/release<NNN>/<NNN>.0/             the release body (a "<NNN>.0" dir under release<NNN>/)
      <domain>_taxonomy_r<NNN>.tsv[.gz]             taxonomy strings (7 ranks, accession + lineage)
      <domain>_metadata_r<NNN>.tsv.gz | .tar.gz     per-genome metadata (.tar.gz only on r207 and 214.0; 214.1+ ships .tsv.gz)
      genomic_files_reps/<domain>_ssu_reps_r<NNN>.fna.gz   16S/SSU representative sequences (>= r220)
      genomic_files_reps/<domain>_ssu_reps_r<NNN>.tar.gz   same, tarball (r207-r214)
      (r202 also keeps SSU as genomic_files_reps/<domain>_ssu_reps_r202.tar.gz; verified live 2026-12-02)

  domain = bac120 | ar53.  Releases <= r202 predate ar53 and publish the archaeal set as ar122,
  so ar53 requests fall through to ar122 there (the manifest records the real URL, never the alias).

Two mirrors are known:
  https://data.gtdb.ecogenomic.org        (default; reachable from here)
  https://data.gtdb.aau.ecogenomic.org    (AAU mirror; DNS resolves, TCP timed out from this host
                                           on 2026-12-02 — kept as --base-url, not probed by default)

Licence: the GTDB **data** (everything fetched here) is CC BY-SA 4.0 — attribution + share-alike.
GTDB-Tk (the toolkit) is GPL-3.0 and is out of scope. Verified at
https://gtdb.ecogenomic.org/licenses on 2026-12-02. Payload commands are gated behind
--i-accept-license, reusing require_license()/KNOWN_LICENSE from marker_refs.py (the same gate
MIDORI2 and BOLD use); `releases` is discovery only and is not gated.

Every run resolves 'latest' (or validates the pinned number) against the live index and records
BOTH the concrete release number and the concrete URL, so the shared store never mixes releases:
a store payload path is keyed on {release, domain, kind, base}.

A cache hit still performs the two tiny index reads (release listing + file listing, a few KB) so
the manifest records the true URL of the row it reports as `hit`; the payload itself is never
re-fetched. `--dry-run` resolves and records the URL and stops before any payload transfer —
use it to inspect a multi-GB file (bac120_metadata is ~289 MB compressed).

Usage:
  gtdb_fetch.py releases
  gtdb_fetch.py taxonomy --release latest --domain bac120|ar53|both --i-accept-license
  gtdb_fetch.py ssu      --release 232 [--domain both] --i-accept-license
  gtdb_fetch.py metadata --release 232 --domain bac120 --dry-run --i-accept-license
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import time

import requests

from dbaccess_common import (RateLimiter, common_args, HEADERS, manifest_append,
                             sidecar_match, sidecar_write, store_payload_path)
from marker_refs import KNOWN_LICENSE, require_license

TOOL = "dbaccess-gtdb 1.0.0"
SOURCE = "gtdb-releases"
DEFAULT_BASE = "https://data.gtdb.ecogenomic.org"
AAU_MIRROR = "https://data.gtdb.aau.ecogenomic.org"
LICENSE_URL = "https://gtdb.ecogenomic.org/licenses"

# GTDB data = CC BY-SA 4.0. Register the entry in the shared KNOWN_LICENSE table that
# marker_refs.require_license() reads, so licence texts keep one home and the gate logic is
# imported (never duplicated). setdefault keeps this idempotent if both modules load.
KNOWN_LICENSE.setdefault(
    "gtdb", "CC-BY-SA-4.0 (attribution + share-alike: derivatives must carry the same licence)")

DOMAIN_ALIASES = {"bac120": ("bac120",), "ar53": ("ar53", "ar122")}
STORE_DOMAIN = "gtdb-releases"
HREF_RE = re.compile(r'href="([^"?#][^"]*)"')
RELEASE_RE = re.compile(r"release(\d+)/?$")
MIN_BYTES = 16  # a real GTDB payload is megabytes; this only catches empty/error bodies

# per-kind suffix preference (most convenient encoding first)
PREFERRED = {"taxonomy": (".tsv.gz", ".tsv"),
             "metadata": (".tsv.gz", ".tsv", ".tar.gz"),
             "ssu": (".fna.gz", ".fna", ".tar.gz")}


def _fail(msg: str):
    raise SystemExit(msg)


def _expect_ok(resp, url: str, what: str) -> None:
    """Loud failure on non-200, including the HTML-error-page case (nginx 404 body)."""
    if resp.status_code == 200:
        return
    body = resp.text or ""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    htmlish = "html" in ctype or body.lstrip().startswith("<")
    _fail(f"GTDB {what} failed: HTTP {resp.status_code} from {url} — "
          f"{'an HTML error page' if htmlish else repr(body[:160])}. "
          f"Browse {url.rsplit('/', 1)[0]}/ for the files this release actually publishes.")


def _links(html: str) -> list[str]:
    """Directory entries from an nginx autoindex page (parent/absolute links dropped)."""
    out = []
    for href in HREF_RE.findall(html or ""):
        if href.startswith(("../", "/", "..", "mailto:")) or href in ("../", ""):
            continue
        out.append(href.split("?", 1)[0])
    return out


def _get(session, url: str, what: str, timeout=(15, 120)):
    """GET with a clean loud failure on transport errors (mirror down / DNS / TLS)."""
    try:
        return session.get(url, headers=HEADERS, timeout=timeout)
    except requests.RequestException as exc:
        _fail(f"GTDB {what} unreachable: {url} — {type(exc).__name__}: {exc}. "
              f"Mirrors: {DEFAULT_BASE} (default), {AAU_MIRROR} (--base-url)")


def _listing(session, url: str, what: str) -> list[str]:
    resp = _get(session, url, what)
    _expect_ok(resp, url, what)
    names = _links(resp.text or "")
    if not names:
        _fail(f"GTDB {what} returned no directory entries (HTTP 200) at {url} — "
              "expected an nginx autoindex; the mirror layout may have changed")
    return names


def list_releases(session, base: str) -> list[int]:
    names = _listing(session, f"{base}/releases/", "releases index")
    rels = sorted({int(m.group(1)) for n in names if (m := RELEASE_RE.match(n))})
    if not rels:
        _fail(f"GTDB releases index at {base}/releases/ lists no release<NNN>/ directories "
              f"(saw {names[:10]!r}) — mirror layout changed")
    return rels


def _parse_version(text: str, url: str) -> int:
    first = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    m = re.search(r"\bv?(\d+)\b", first)
    if not m:
        _fail(f"GTDB VERSION file at {url} is unreadable ({first[:80]!r}) — expected 'v232'")
    return int(m.group(1))


def resolve_latest(session, base: str, rels: list[int]) -> tuple[int, str]:
    """'latest' -> the concrete release number, via releases/latest/VERSION[.txt]."""
    for name in ("VERSION.txt", "VERSION"):  # .txt from r207 on; bare VERSION on r202 and older
        url = f"{base}/releases/latest/{name}"
        resp = _get(session, url, "latest VERSION lookup", timeout=(15, 60))
        if resp.status_code != 200:
            continue
        rel = _parse_version(resp.text or "", url)
        if rel not in rels:
            _fail(f"GTDB latest resolves to r{rel} ({url}) but {base}/releases/ lists "
                  f"{rels} — the pointer and the index disagree; pass --release explicitly")
        return rel, url
    _fail(f"GTDB has no readable releases/latest/VERSION[.txt] on {base} — "
          "pass a concrete --release (see the `releases` subcommand)")


def resolve_release(session, base: str, spec: str, rels: list[int]) -> tuple[int, str]:
    """('latest'|'232'|'r232'|'release232'|'232.0') -> (release number, version-file URL or -)."""
    s = str(spec or "latest").strip().lower()
    if s in ("latest", ""):
        return resolve_latest(session, base, rels)
    m = re.fullmatch(r"(?:r|release|v)?(\d+)(?:\.\d+)?", s)
    if not m:
        _fail(f"--release {spec!r} is not a GTDB release (use 'latest' or a number like 232)")
    rel = int(m.group(1))
    if rel not in rels:
        _fail(f"GTDB r{rel} is not published on {base} — available: {rels}")
    return rel, "-"


def release_dir(session, base: str, rel: int) -> str:
    """<base>/releases/release<NNN>/<NNN>.0/ — the '<NNN>.0' sub-dir holds the files."""
    outer = f"{base}/releases/release{rel}/"
    names = _listing(session, outer, f"r{rel} release directory")
    sub = [n.rstrip("/") for n in names if re.fullmatch(rf"{rel}\.\d+/", n)]
    if sub:
        return f"{outer}{max(sub, key=lambda s: tuple(map(int, s.split('.'))))}/"
    return outer  # layout without the ".0" level (older / future)


def _expected(kind: str, domain: str, rel: int) -> list[str]:
    """Filenames this (kind, domain, release) is known to use — used in loud error messages."""
    out = []
    stems = {"taxonomy": "_taxonomy_r", "metadata": "_metadata_r", "ssu": "_ssu_reps_r"}
    for d in DOMAIN_ALIASES[domain]:
        for ext in PREFERRED[kind]:
            out.append(f"{d}{stems[kind]}{rel}{ext}")
    if kind == "ssu":  # <= r202 ancient layout in the release root
        out += [f"{d}_ssu_r{rel}{e}" for d in DOMAIN_ALIASES[domain] for e in (".fna.gz", ".fna")]
    return out


def _file_regex(kind: str, domain: str, rel: int) -> re.Pattern:
    d = "(?:" + "|".join(DOMAIN_ALIASES[domain]) + ")"
    if kind == "taxonomy":
        return re.compile(rf"^{d}_taxonomy_r{rel}\.(tsv(?:\.gz)?)$")
    if kind == "metadata":
        return re.compile(rf"^{d}_metadata_r{rel}\.(tsv(?:\.gz)?|tar\.gz)$")
    return re.compile(rf"^{d}_ssu(?:_reps)?_r{rel}\.(fna(?:\.gz)?|tar\.gz)$")


def _pick(names: list[str], kind: str, domain: str, rel: int) -> str | None:
    pat = _file_regex(kind, domain, rel)
    hits = [n for n in names if pat.match(n)]
    if not hits:
        return None
    for ext in PREFERRED[kind]:
        for hit in hits:
            if hit.endswith(ext):
                return hit
    return sorted(hits)[0]


def resolve_file(session, base: str, rel: int, domain: str, kind: str,
                 rdir: str) -> tuple[str, str]:
    """(filename, absolute URL) — listing-driven, so a renamed/aliased file is never guessed."""
    dirs = [rdir]
    if kind == "ssu":  # reps live under genomic_files_reps/ from r207 on, in the root before
        dirs = [rdir + "genomic_files_reps/", rdir]
    last_names: list[str] = []
    for d in dirs:
        last_names = _listing(session, d, f"r{rel} {domain} {kind} index")
        best = _pick(last_names, kind, domain, rel)
        if best:
            return best, d + best
    _fail(f"GTDB r{rel} publishes no {kind} file for {domain} under {rdir} — looked for "
          f"{_expected(kind, domain, rel)}; the last directory listed {len(last_names)} entries, "
          f"e.g. {sorted(last_names)[:8]}")


def _format_of(name: str) -> str:
    """Payload format. Compression is part of the value so qc_check does not read a .gz as text."""
    for ext, fmt in ((".tar.gz", "tar.gz"), (".tsv.gz", "tsv.gz"), (".tsv", "tsv"),
                     (".fna.gz", "fasta.gz"), (".fasta.gz", "fasta.gz"),
                     (".fna", "fasta"), (".fasta", "fasta")):
        if name.endswith(ext):
            return fmt
    return "gz" if name.endswith(".gz") else "txt"


def _ext_of(name: str) -> str:
    """Store extension: keep the compression suffix (tsv.gz / fna.gz / tar.gz)."""
    parts = name.split(".")
    return ".".join(parts[-2:]) if len(parts) > 2 and parts[-1] == "gz" else parts[-1]


def _assert_gzip(path: str, url: str) -> None:
    """Magic bytes + full stream decompression: a truncated or HTML-mislabelled .gz fails here."""
    with open(path, "rb") as fh:
        magic = fh.read(2)
    if magic != b"\x1f\x8b":
        os.unlink(path)
        _fail(f"GTDB payload is not gzip (magic {magic!r}) from {url} — the mirror served a "
              "plain or error body under a .gz name")
    total = 0
    try:
        with gzip.open(path, "rb") as gz:
            while True:
                block = gz.read(1 << 20)
                if not block:
                    break
                total += len(block)
    except (OSError, EOFError, gzip.BadGzipFile) as exc:  # BadGzipFile subclasses OSError
        os.unlink(path)
        _fail(f"GTDB payload is not valid gzip ({exc}) from {url} — truncated or corrupt download")
    if total == 0:
        os.unlink(path)
        _fail(f"GTDB gzip payload decompresses to 0 bytes from {url}")


def download(session, url: str, dest: str, limiter: RateLimiter) -> int:
    """Stream url -> dest with retry/backoff (3 attempts); loud on 404/HTML/empty/bad-gzip."""
    last_err: Exception | None = None
    for attempt in range(3):
        limiter.wait()
        try:
            resp = session.get(url, headers=HEADERS, stream=True, timeout=(15, 600))
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if resp.status_code != 200:
                _expect_ok(resp, url, "download")  # always raises
            tmp = dest + ".part"
            os.makedirs(os.path.dirname(os.path.abspath(tmp)), exist_ok=True)
            head, written = b"", 0
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(1 << 20):
                    if len(head) < 65536:
                        head += chunk[: 65536 - len(head)]
                    fh.write(chunk)
                    written += len(chunk)
            if "html" in ctype or head.lstrip().startswith(b"<"):
                os.unlink(tmp)
                _fail(f"GTDB returned an HTML page instead of data: HTTP 200 from {url} — "
                      f"{head[:160]!r}")
            if written < MIN_BYTES:
                os.unlink(tmp)
                _fail(f"GTDB payload is empty or truncated ({written} bytes) from {url}")
            if dest.endswith(".gz"):
                _assert_gzip(tmp, url)
            os.replace(tmp, dest)
            sidecar_write(dest)
            return written
        except SystemExit:
            raise
        except Exception as err:  # noqa: BLE001 - retried, then surfaced below
            last_err = err
            time.sleep(2 * (attempt + 1))
    raise SystemExit(f"GTDB download failed after 3 attempts: {url}: {last_err}")


def head_size(session, url: str) -> str:
    """HEAD the resolved URL so --dry-run also proves the file is served (and its size)."""
    try:
        resp = session.head(url, headers=HEADERS, timeout=(15, 60))
    except requests.RequestException as exc:
        _fail(f"GTDB HEAD unreachable: {url} — {type(exc).__name__}: {exc}")
    if resp.status_code != 200:
        _fail(f"GTDB HEAD failed: HTTP {resp.status_code} from {url} — the release index lists "
              "this name but the mirror does not serve it")
    return str(resp.headers.get("Content-Length", "-"))


def cmd_releases(session, args, base: str) -> list[dict]:
    """List published releases and resolve 'latest' to a concrete number (no payload)."""
    rels = list_releases(session, base)
    rel, vurl = resolve_release(session, base, args.release, rels)
    print(json.dumps({"base": base, "releases": rels, "resolved": rel,
                      "version_url": vurl, "license": KNOWN_LICENSE["gtdb"],
                      "license_url": LICENSE_URL}))
    # resolution evidence: the accession carries the number, so a moved 'latest' adds a new row
    # instead of being swallowed by manifest de-duplication on (accession, source, path)
    return [{"accession": f"gtdb_r{rel}_release_resolution", "source": SOURCE,
             "url": vurl if vurl != "-" else f"{base}/releases/", "path": "-",
             "tool": TOOL, "format": "json", "cache": "-"}]


def cmd_payload(session, args, base: str, kind: str) -> list[dict]:
    rels = list_releases(session, base)
    rel, vurl = resolve_release(session, base, args.release, rels)
    domains = ["bac120", "ar53"] if args.domain in (None, "both") else [args.domain]
    rdir = release_dir(session, base, rel)
    limiter = RateLimiter(0.5)
    rows = []
    for domain in domains:
        name, url = resolve_file(session, base, rel, domain, kind, rdir)
        identity = {"slug": f"gtdb_r{rel}_{domain}_{kind}", "release": rel, "domain": domain,
                    "kind": kind, "base": base}
        dest = store_payload_path(STORE_DOMAIN, identity, _ext_of(name))
        row = {"accession": f"gtdb_r{rel}_{domain}_{kind}", "source": SOURCE, "url": url,
               "path": dest, "tool": TOOL, "format": _format_of(name)}
        if args.dry_run:
            size = head_size(session, url)
            print(json.dumps({"would_fetch": url, "release": rel, "domain": domain,
                              "kind": kind, "bytes": size}))
            rows.append({**row, "path": "-", "cache": "-"})
            continue
        if sidecar_match(dest) and not args.refresh:
            rows.append({**row, "cache": "hit"})
            continue
        written = download(session, url, dest, limiter)
        print(json.dumps({"fetched": url, "bytes": written, "path": dest}))
        rows.append({**row, "cache": "miss"})
    print(json.dumps({"release": rel, "version_url": vurl, "domains": domains}))
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="GTDB release retrieval (taxonomy / SSU reps / metadata) under the manifest.tsv contract",
        epilog="GTDB data is CC BY-SA 4.0 (https://gtdb.ecogenomic.org/licenses): payload "
               "subcommands require --i-accept-license. Mirrors: default "
               f"{DEFAULT_BASE}; alternate {AAU_MIRROR} via --base-url.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    common_args(ap)
    ap.add_argument("cmd", choices=["releases", "taxonomy", "ssu", "metadata"],
                    help="releases = list/resolve; taxonomy/ssu/metadata = fetch that payload")
    ap.add_argument("--release", default="latest",
                    help="release number (232, r232, 232.0) or 'latest' — resolved live and recorded")
    ap.add_argument("--domain", choices=["bac120", "ar53", "both"], default=None,
                    help="bac120 | ar53 | both (required for taxonomy/metadata; default both for ssu)")
    ap.add_argument("--base-url", default=os.environ.get("GTDB_BASE_URL", DEFAULT_BASE),
                    help=f"GTDB data mirror root (default {DEFAULT_BASE}; env GTDB_BASE_URL; "
                         f"AAU mirror {AAU_MIRROR})")
    ap.add_argument("--dry-run", action="store_true",
                    help="resolve + record the URL and stop before transferring the payload")
    ap.add_argument("--i-accept-license", action="store_true",
                    help="accept GTDB's CC BY-SA 4.0 terms (attribution + share-alike) before downloading")
    args = ap.parse_args(argv)
    args.outdir = (args.outdir or "").rstrip("/") or "./work/database-access"
    base = args.base_url.rstrip("/")

    if args.cmd != "releases":
        require_license(args, "gtdb")  # gate before any filesystem or network I/O
        if args.domain is None:
            if args.cmd != "ssu":
                _fail(f"{args.cmd} needs --domain bac120|ar53|both")
            args.domain = "both"
    os.makedirs(args.outdir, exist_ok=True)

    session = requests.Session()
    rows = (cmd_releases(session, args, base) if args.cmd == "releases"
            else cmd_payload(session, args, base, args.cmd))
    mpath = manifest_append(args.outdir, rows, TOOL)
    print(json.dumps({"rows": len(rows), "license_notes": [KNOWN_LICENSE["gtdb"]]}))
    print(mpath)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
