---
name: taxbackdrop-taxonomy-backbone
description: Retrieval runbook for the taxonomy domain — NCBI Datasets v2 taxonomy endpoints (summary/names/children via the pinned datasets CLI), Catalogue of Life Extended Release via ChecklistBank API, and GTDB release files (bac120/ar53 taxonomy, SSU/16S representative sequences, metadata; CC BY-SA 4.0, licence-gated). Includes the frozen GBIF-Backbone → COL XR migration rule every consumer must know since rgbif 3.9. Use when resolving names to canonical IDs, synonyms or children lists, or fetching a GTDB release.
version: 1.1.0
updated: "2026-12-02"
triggers:
  - "taxonomy lookup"
  - "ncbi taxonomy"
  - "catalogue of life"
  - "name resolution"
  - "gtdb"
  - "genome taxonomy"
disable-model-invocation: true
---

# Taxonomy Backbone (run module)

> Three sources, fetch-only, no new heavy dependencies. This module does NOT parse or compare taxonomies — it retrieves backbone evidence files under the manifest contract.

## The 2025+ backbone rule (state this to every consumer)

**GBIF's Backbone Taxonomy is frozen (last updated 2023) and Catalogue of Life Extended Release (COL XR) is GBIF's new default taxonomy.** Consumers using occurrence APIs must migrate their `checklistKey` to GBIF's COL XR key `7ddf754f-d193-4cc9-b351-99906754a03b` (alpha-numeric taxon keys, not legacy numeric ones). The `rgbif 3.9.0` breaking-change note documents the same migration. Biodb-fetch's colxr source defaults to that key.

## Source selection

| Need | Source | Why |
| --- | --- | --- |
| NCBI-centric lineage, species children, synonyms along GenBank records | `scripts/taxonomy.py ncbi` (Datasets v2 taxonomy endpoints) | Same binary already pinned; taxonomy is now a first-class Datasets dataset |
| Name → canonical ID across checklists, synonym flattening, GBIF-facing work | `scripts/taxonomy.py colxr` (ChecklistBank REST) | COL XR is the live authoritative backbone |
| Marine taxa: AphiaIDs for OBIS joins, fuzzy matching, synonym/vernacular flattening | `scripts/taxonomy.py worms` (WoRMS REST, marinespecies.org) | OBIS keys on AphiaID; WoRMS is the marine backbone — fuzzy `AphiaRecordsByMatchNames`, synonyms, common names |
| Prokaryote genome taxonomy: GTDB ranks, per-genome metadata, 16S/SSU representative sequences | `scripts/gtdb_fetch.py` (GTDB release files, `data.gtdb.ecogenomic.org`) | GTDB's rank-normalised (d→s) taxonomy is the prokaryote reference for MAG/isolate work; `bac120` + `ar53` are its two marker sets |

## Contract

Every call appends to `--outdir/manifest.tsv` (contract v2). `source` values: `ncbi-datasets-taxonomy`, `checklistbank-colxr`, `worms-rest-aphia`, `gtdb-releases`. Children packages come as Datasets zips (record under `format=json`, path the zip).

GTDB rows are release-keyed so the shared store never mixes releases: `accession = gtdb_r<REL>_<domain>_<kind>` (e.g. `gtdb_r232_bac120_taxonomy`), and both the **resolved release number and the concrete URL** are recorded. `format` carries the compression (`tsv.gz`, `fasta.gz`, `tar.gz`) so `qc_check.py` does not read a gzip body as plain text. `--release latest` is resolved live against `releases/latest/VERSION.txt`; `--dry-run` records the URL and skips the transfer.

## Coverage (state this to consumers)

- GTDB covers **Bacteria (`bac120`) and Archaea (`ar53`)** only — no eukaryotes, no viruses. For those use NCBI / COL XR / SILVA.
- `taxonomy` = one lineage string per genome (7 ranks `d__`→`s__`); `metadata` = per-genome assembly/quality table; `ssu` = 16S/SSU **representative** sequences only (one per species cluster), not a full 16S database.
- `ssu` files exist under `genomic_files_reps/` from **r207** (as `.tar.gz` on r207–r214, `.fna.gz` from r220); r202 also ships it as `genomic_files_reps/<domain>_ssu_reps_r202.tar.gz` (verified live 2026-12-02), so r202 resolves too.
- Releases ≤ **r202** predate `ar53`: the archaeal set is published as `ar122`. The script falls through to `ar122` and the manifest records the real URL, never the alias.
- `bac120_metadata` is **~289 MB compressed** (r232) — use `--dry-run` first if you only need to confirm the URL.

## Licence gate (CC BY-SA 4.0)

GTDB **data** (everything this script fetches) is **CC BY-SA 4.0** — attribution **and share-alike**: any derivative you redistribute must carry the same licence. GTDB-Tk (the toolkit) is GPL-3.0 and out of scope. Verified at <https://gtdb.ecogenomic.org/licenses> on 2026-12-02. `taxonomy` / `ssu` / `metadata` refuse to run without `--i-accept-license` (the shared `require_license` + `KNOWN_LICENSE` gate from `marker_refs.py`, same as MIDORI2/BOLD); `releases` is discovery only and is not gated.

## Procedure

```bash
pixi run python3 scripts/taxonomy.py ncbi --query "Mytilus galloprovincialis" --out ./work/database-access/
pixi run python3 scripts/taxonomy.py ncbi --taxid 292547 --children
pixi run python3 scripts/taxonomy.py colxr --name "Mediterranean mussel"
pixi run python3 scripts/taxonomy.py worms --name "Thunnus thynnus" --fuzzy --synonyms --vernacular --out ./work/database-access/

# GTDB (license-gated; --release accepts latest | 232 | r232 | 232.0)
python3 scripts/gtdb_fetch.py releases                       # list releases + resolve 'latest'
python3 scripts/gtdb_fetch.py metadata --release latest --domain bac120 --dry-run --i-accept-license
python3 scripts/gtdb_fetch.py taxonomy --release 232 --domain both --i-accept-license
python3 scripts/gtdb_fetch.py ssu --release 232 --i-accept-license   # --domain defaults to both
python3 scripts/qc_check.py --outdir ./work/database-access/
```

`--base-url` selects a mirror (default `https://data.gtdb.ecogenomic.org`; the AAU mirror
`https://data.gtdb.aau.ecogenomic.org` resolves in DNS but timed out from this host on 2026-12-02).
`--refresh` bypasses the shared store; a cache hit still reads the two tiny index pages so the
manifest records the true URL, but never re-downloads the payload.

## Pitfalls (baked into the module)

1. **Name-first, taxid-second**: NCBI accepts both; species-rank queries change with taxonomy edits — pin the taxid in the consumer once resolved.
2. **Taxonomy propagation lag**: changes take days to flow from NCBI Taxonomy into GenBank/RefSeq/Datasets views — a mismatch is not an error; record it in the manifest notes.
3. **COL XR ≠ NCBI Taxonomy**: they disagree at ranks and synonym sets; never silently join across backbones — fetch both and let the consumer decide.
4. **Ambiguous vernacular names**: common names resolve to many usages; prefer scientific names + explicit `dataset`.
5. **GTDB release directories are two levels deep**: files live in `releases/release<REL>/<REL>.0/`, and the filenames carry the release number (`bac120_taxonomy_r232.tsv.gz`). Never build a GTDB URL by hand — the script resolves through the live index because the naming changed across releases (metadata `.tar.gz` on r207–r214, SSU in the release root before r207).
6. **`latest` moves**: r232 was current on 2026-12-02. Pin the number in a consumer once resolved and re-run only deliberately; the store path is keyed on the release, so an unpinned `latest` silently swaps payloads between runs.
7. **GTDB taxonomy is not NCBI taxonomy**: GTDB renames and re-ranks (e.g. `p__Firmicutes` → `p__Bacillota` in recent releases). Never join GTDB lineages to NCBI taxids by name without an explicit mapping; fetch both and keep the provenance in the manifest.

## Signature library

| Signature | Likely cause | Fix |
| --- | --- | --- |
| `datasets summary taxonomy` empty for a valid name | propagation lag or name variant | retry with taxid; check the taxonomy updates page |
| `ChecklistBank 404 on dataset key` | the pinned `checklistKey` rotated | re-resolve COL XR key from GBIF migration docs; never hardcode in consumers |
| `HTTP 429` on api.checklistbank.org | burst above fair use | the script's RateLimiter handles it; raise spacing for batch loops |
| WoRMS returns empty for a real marine name | name variant, non-marine placement, or lag | retry with `--fuzzy` (`AphiaRecordsByMatchNames`); check `marine_only` semantics |
| WoRMS name-usage `status` is unaccepted | synonym of the current concept | follow `valid_AphiaID`/accepted name in the response; never silently treat synonyms as accepted |
| `Zip-only children package` | expected — `--children` returns a data-package zip | unzip downstream; manifest row records the zip |
| `GTDB r<N> is not published … available: [...]` | typo, or the release predates the mirror's retention | pick a number from the list; older releases are not back-filled |
| `GTDB … publishes no <kind> file for <domain>` | that release/domain genuinely lacks it (e.g. no `_ssu_reps_` before r207) | read the error: it lists the expected filenames and the directory contents; use an older/newer release |
| `GTDB payload is not valid gzip` / `not gzip (magic …)` | truncated transfer, or a mirror serving an error page under a `.gz` name | the script deletes the partial file — re-run; if it repeats, switch `--base-url` |
| `GTDB returned an HTML page instead of data` | 200 response whose body is an error/portal page | the URL is wrong for this release; re-resolve by listing instead of pasting a URL |
| `GTDB … unreachable … ConnectTimeout` | mirror down, blocked egress, or the AAU mirror from a restricted network | retry the default mirror; do not treat a timeout as "no such file" |
| `License gate: gtdb is CC-BY-SA-4.0` | `--i-accept-license` omitted | read <https://gtdb.ecogenomic.org/licenses>, then pass the flag; share-alike binds any redistributed derivative |

## Handoff

Pass `--outdir` + `manifest.tsv` to the consumer; name→ID joins live downstream of this module. GTDB payloads arrive gzipped (`tsv.gz` / `fasta.gz`, or `tar.gz` on r207 and 214.0 metadata) — the consumer decompresses; this module never unzips into the store.