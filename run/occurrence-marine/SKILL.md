---
name: taxbackdrop-occurrence-marine
description: Retrieval runbook for biodiversity occurrence data — marine via OBIS (pyobis public REST API, scientificname/taxonid/datasetid/nodeid/year/depth/WKT filters, no credentials) and global/terrestrial via GBIF (api.gbif.org/v1 occurrence search and count, plus asynchronous authenticated downloads that carry a key and DOI). Covers occurrences, species checklists, dataset metadata, per-record licence gating (GBIF CC0 / CC-BY / CC-BY-NC), the 300-record page size and 100,000-record deep-paging ceiling, and the credential env-var gate. Use when a pipeline needs species occurrence records for a region — at sea (OBIS) or on land/anywhere (GBIF).
version: 1.0.1
updated: "2026-11-17"
triggers:
  - "obis occurrence"
  - "gbif occurrence"
  - "gbif download"
  - "marine occurrence data"
  - "species distribution marine"
  - "obis checklist"
disable-model-invocation: true
---

# Occurrence — OBIS + GBIF (run module)

> Fetch-only module for the two large occurrence aggregators: **OBIS** (Ocean Biodiversity Information System — marine, harvested from thousands of datasets) and **GBIF** (Global Biodiversity Information Facility — terrestrial, freshwater and marine, with citable DOI downloads). Both deliver occurrence records under the manifest v2 contract (`contract_version` 2, `cache` column). No credentials are needed for search; GBIF **downloads** need a GBIF account supplied through environment variables.

## Contract

| Field | OBIS | GBIF |
| --- | --- | --- |
| `source` | `obis-api-occurrence` / `obis-api-checklist` / `obis-api-dataset` | `gbif-occurrence-search` / `gbif-occurrence-count` / `gbif-occurrence-download` |
| Payload | `json` (API record dump) | `jsonl` (one record per line), `zip` (SIMPLE_CSV or DWCA archive) |
| Row `url` | the executed API URL (`pyobis` `api_url`) | search: the paged query URL; download: **the DOI link** `https://doi.org/<doi>` |
| Row `accession` | the scientific name queried | search/count: `gbif_occurrence:<selector>`; download: `gbif_download_<key>` |
| Credentials | none (public tier) | none for `search`/`count`; `download` needs `GBIF_USER`, `GBIF_PASSWORD`, `GBIF_EMAIL` |
| Records' ID spine | `AphiaID` (WoRMS) | GBIF `taxonKey` / `datasetKey` / `key` (occurrenceID) |
| Licence | per dataset, recorded by OBIS | **per record**: CC0 1.0, CC BY 4.0 or CC BY-NC 4.0 (`license` field) |

## Source selection

| Need | Command |
| --- | --- |
| Marine occurrence points (+ WKT region, year window) | `scripts/occurrence_marine.py occurrence --name "Chelonia mydas" --wkt "POLYGON((...))" --from-year 2010 --to-year 2024` |
| Species checklist under a taxon (OBIS) | `scripts/occurrence_marine.py checklist --name "Perciformes"` |
| Dataset metadata (coverage, institutions, record counts) | `scripts/occurrence_marine.py datasets --name "Chelonia mydas"` |
| Name → AphiaID (+synonyms, vernaculars) | `scripts/taxonomy.py worms --name "Thunnus thynnus" --synonyms --vernacular` |
| Global/terrestrial occurrence points, ≤10,000 rows | `scripts/occurrence_gbif.py search --scientific-name "Chelonia mydas" --country AU --year 2010,2024 --limit 300` |
| One-off count for a filter set | `scripts/occurrence_gbif.py count --scientific-name "Chelonia mydas" --country AU` |
| Full predicate as an archive (any size), citable | `scripts/occurrence_gbif.py download --taxon-key 2442225 --country AU --format dwca --i-accept-license` (needs the three env vars) |
| Resume a download that outlived `--timeout` | `scripts/occurrence_gbif.py resume --key 0001005-130906152512535` |

`--scientific-name` / `--taxon-key` / `--dataset-key` are mutually exclusive (one primary selector; the remaining flags AND with it). Common flags (`--outdir`, `--refresh`, `--email`, `--api-key`) work before **and** after the subcommand.

## Flow (GBIF)

1. **Select** — `search`, `count` or `download`; one primary selector plus optional `--country`, `--year A,B`, `--wkt`, `--basis-of-record`.
2. **Resolve** — `count` and `download` turn a name into a GBIF backbone taxonKey via `/species/match` (needed because `/occurrence/count` has no `scientificName` parameter and download predicates key on `TAXON_KEY`). The match (`usageKey`, `rank`, `matchType`, `confidence`) is echoed in the command's JSON output — record it in the consumer's provenance.
3. **Retrieve** — `search` pages `/occurrence/search` in **300-record pages** into one JSON-lines store file; `count` is a single tiny call (no payload, manifest row with `path = -`).
4. **Download** — `download` gates on `--i-accept-license`, POSTs the predicate to `/occurrence/download/request`, polls `/occurrence/download/{key}` with backoff until `SUCCEEDED`, then streams the archive into the store and verifies the ZIP magic bytes.
5. **Record** — the manifest row carries `accession = gbif_download_<key>`, `url = https://doi.org/<doi>`, and `tool` carrying `download-key`, `doi` and `total-records`; the same fields plus the predicate land in the store identity sidecar `<payload>.zip.meta.json`. Cite the DOI in downstream outputs.

## Licence gate (GBIF)

GBIF records are licensed **per record** — CC0 1.0, CC BY 4.0 or CC BY-NC 4.0 — and CC BY-NC rows can appear in any result set, including marine ones. Therefore:

- `download` refuses to run without `--i-accept-license` (same gate style as `scripts/marker_refs.py require_license`); accepting means accepting that **CC BY-NC rows may be present**.
- Every `search` JSON line keeps its `license` field (it is never dropped), and the command prints the licence note. Consumers **must filter on the license column** before any commercial or redistribution use, and carry attribution for CC BY rows.
- `download`'s own `license` field (from the archive request) is recorded in the store identity sidecar.

## Credential gate (GBIF download only)

`download` reads `GBIF_USER` (account username), `GBIF_PASSWORD` and `GBIF_EMAIL` (notification address) **from the environment only**:

- never accepted as CLI arguments (they would land in shell history and in the manifest row);
- checked **before any network call** — a missing variable fails immediately with a message naming exactly which variables are missing;
- never written to the store, the manifest, the store identity sidecar, logs or error messages; the echoed download request is sanitised to `format` + `predicate` (no creator, no notification address).

`resume` needs **no** credentials: download status and the archive link are public once the download exists.

## Pitfalls (baked into the module + runbook)

1. **WKT is a filter, not a projection** — geometry filters run server-side; verify the polygon in the consumer's map layer, not here. GBIF wants anticlockwise rings (`POLYGON((...))` / `MULTIPOLYGON`), else the predicate means "everything except the polygon".
2. **Year windows**: pass 4-digit years; a 1-2 digit year means AD 98. `--year A,B` is an **inclusive range** in both search and download (mirrored as `>= A` AND `<= B` predicates).
3. **Deep paging ceiling (GBIF)**: `/occurrence/search` pages at **300 records** and caps the offset at **100,000** (live: `offset=100000&limit=1` returns an empty page; `offset=100000&limit=2` returns HTTP 400 `Max offset of 100001 exceeded`). `--limit` is therefore capped at 10,000 here and any `offset + limit > 100000` is refused before the network. For bigger pulls use `download`; for moderately bigger ones split by year or WKT tile.
4. **`/occurrence/count` is not the search filter set**: it accepts taxonKey/datasetKey/country/year/basisOfRecord/issue/publishingCountry/isGeoreferenced/protocol/typeStatus but **not** `scientificName`, `q` or `geometry` (HTTP 400 `Invalid parameter name`). The `count` subcommand resolves the name first and falls back to `/occurrence/search?limit=0` when `--wkt` is given; the JSON output names the endpoint that answered (`endpoint`). A comma list of countries is **summed one tiny call per country**, because `/occurrence/count` rejects a comma list and silently ignores repeated `country` params (live: `country=AU&country=NZ` returns AU's count; summing AU+NZ matched `/occurrence/search`'s OR count exactly).
5. **GBIF ≠ OBIS record IDs**: join on scientific name, and on GBIF `taxonKey` ↔ AphiaID via the `taxonomy` domain's `worms` source — never on occurrence IDs.
6. **Download keys are resumable, links are not eternal**: on `--timeout` the key is printed and `resume --key …` continues without resubmitting. Archives are erased after GBIF's `eraseAfter` window — copy the DOI and the store path into the consumer's manifest rather than re-downloading later.
7. **`429` is expected** on long search loops: GBIF guarantees no request rate ("may be rate limited depending on server load"). The script honours `Retry-After` when present, backs off exponentially and gives up after 5 attempts, telling you to use `download` instead.
8. **Dropped/flagged-quality records**: OBIS carries QC flags and `dropped` statuses; GBIF carries `issues`. This module returns what the API returns, fields included — the consumer decides.
9. **Name-to-ID drift**: taxonomy edits propagate; pin the AphiaID / GBIF taxonKey and record it in the consumer's manifest.

## Signature library

| Signature | Likely cause | Fix |
| --- | --- | --- |
| `pyobis` import error in scripts | ran outside the pixi env | `pixi run python3 scripts/occurrence_marine.py …` (pyobis 1.6.2 in pixi.toml) |
| `gbif: GBIF download needs credentials from the environment; missing …` | env vars unset | `export GBIF_USER=… GBIF_PASSWORD=… GBIF_EMAIL=…` (never as CLI args) |
| `HTTP 403: Access is denied` on the download POST | wrong account or password | re-check `GBIF_USER`/`GBIF_PASSWORD`; the message never echoes them |
| `deep paging refused: … past the documented ceiling (100000)` | offset+limit beyond the search cap | drop `--offset`, split by `--year`/`--wkt`, or use `download` |
| `Max offset of 100001 exceeded` in a body | the same ceiling hit server-side | as above |
| `Invalid parameter name: scientificName` (or `geometry`) | calling `/occurrence/count` directly | use the `count` subcommand — it resolves names and falls back to search |
| `GBIF download <key> still PREPARING after …s` | large predicate, queue time | `resume --key <key>`; the key is printed in the error |
| `did not return a zip archive (magic b'<')` | expired/erased archive or an HTML error page | re-run the download (new key) or check `eraseAfter` |
| `no records for this query` | name variant / too-restrictive filters | drop `--wkt` first, then widen `--year`; fuzzy-resolve the name via `species/match` |
| `POLYGON((...))` rejected server-side | malformed WKT (ring order, unclosed ring) | validate the WKT (anticlockwise, closed ring) before re-submitting |
| Records lack coordinates | absence-only records or eDNA-detection rows | check OBIS `Dropped`/`flags` or GBIF `issues`; document the consumer choice |

## Handoff

Pass `--outdir` + `manifest.tsv` to the consumer. Occurrence interpretation, mapping, region joins and OBIS↔GBIF cross-checks stay downstream (`occurrence-crosscheck`, `geocoding`, `data-visualization`). For GBIF downloads, hand on the DOI as well as the local path — it is the citable object.
