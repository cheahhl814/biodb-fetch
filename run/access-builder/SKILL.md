---
name: access-builder
description: Execute database retrieval under the manifest.tsv contract across five domains with source-routing rules — ncbi (Entrez + Datasets CLI), reads (ENA-first → SRA → STRIDES), geo (SuperSeries detection), id-mapping (BioMart bulk, REST single, UniProt async) plus UniProtKB record/sequence retrieval (accession lists, streamed queries, proteomes; release-scoped cache), orthologs-precomputed (OrthoDB/Compara/OMA/eggNOG). Use when a consumer skill needs records, sequences, FASTQs, ID maps, or precomputed orthologs.
version: 1.0.1
updated: "2026-11-17"
triggers:
  - "download genome"
  - "entrez search fetch"
  - "download sra fastq"
  - "geo superarray super"
  - "map ids bulk"
  - "precomputed orthologs"
disable-model-invocation: true
---

# Access Builder (run phase)

> The main retrieval phase. Routes each question to the right source using the decision rules below, executes via `scripts/`, and emits every artifact under the **manifest.tsv contract** (see §Contract).

## Inputs / Outputs contract

### Inputs

| Path | Source | Required? |
| --- | --- | --- |
| `contract.json` (verdict ≥ GO-WITH-WARNINGS) | `access-preflight` | yes |
| Consumer request: domain, IDs/accessions, output dir | consumer skill | yes |

### Outputs

| Path | Owner | Format | Notes |
| --- | --- | --- | --- |
| Downloaded files in `--outdir` | this skill | per-domain | FASTA/FASTQ/tabelar/JSON |
| `--outdir/manifest.tsv` | this skill | TSV | **the contract** — one row per written file |
| `run-report.md` | this skill | Markdown | per-request summary |

## The manifest.tsv contract (what consumers depend on)

Every fetch script writes/append-merges `manifest.tsv` with EXACTLY these columns:

| Column | Content |
| --- | --- |
| `accession` | input identifier used |
| `source` | actually-used endpoint (mirror recorded if rerouted) |
| `url` | exact URL fetched (`-` for CLI-mediated local dumps) |
| `path` | local file path |
| `md5` | md5 of the written file |
| `bytes` | file size |
| `retrieval_date` | ISO8601 UTC |
| `tool` | e.g. `datasets 18.38.0` / `requests 2.x` |
| `format` | `fasta`/`fastq`/`gff`/`json`/`tsv`/`txt` |
| `contract_version` | `2` — consumer preflights assert this exists and is ≥ expected (v2 = v1 + `cache` column; v1 manifests predate the shared store and FAIL qc) |
| `cache` | `hit` / `miss` / `-` — whether the payload came from the shared store (`hit` rows need an md5 to verify) |

Consumers must read ONLY the manifest and MUST NOT parse the skill's internals. If a consumer needs a transform (e.g. decompress, filter), do it downstream of the manifest row.

## Routing rules (the distillation of 15 reference topics)

### Domain 1 — `ncbi` (Entrez E-utilities + Datasets v2)

**The single most important fact:** ESearch returns *UIDs*, not records. Content comes from EFetch/ESummary (or Datasets). Forgetting this is the most common Entrez mistake.

**Datasets-vs-E-utilities rule:** genomes, gene records, and precomputed orthologs → `datasets` CLI; everything else (PubMed, SRA queries beyond accession resolution, dbSNP, ClinVar, taxonomy…) → E-utilities.

- Search: `scripts/ncbi_fetch.py search --db nucleotide --query 'Homo sapiens[ORGN] AND BRCA1[Gene Name]'`
  - Inspect `QueryTranslation` — build field-qualified queries (`[ORGN]`, `[Gene Name]`) so results are translation-stable.
  - >10K results: `usehistory=y` (WebEnv/QueryKey), fetch server-side in chunks; never loop retmax through the full UID list.
- Fetch: `scripts/ncbi_fetch.py fetch --db nucleotide --uids <ids> --rettype fasta --out <dir>`
- Link: `scripts/ncbi_fetch.py link --db-from gene --db-to pubmed --uids <ids>`
- Bulk/genome: `scripts/ncbi_datasets.py genome --accession GCA_000008985.4 --include genome,gff3,cds --out <dir>`
- Pitfalls baked into the scripts: `retmax` caps, weekly index lag (a record can exist but not be searchable for ~1 week), WebEnv TTL (forgetting history after ~2h idle), EPost 200-ID limit, XML schema brittleness in Entrez (ESummary XML changed repeatedly); prefer JSON where the API supports it.

### Domain 2 — `reads` (SRA/ENA/STRIDES)

**Mirror order: ENA first** (plain HTTPS + md5 in the API response — simplest), then SRA direct, then STRIDES/cloud mirrors.

- Resolve: `scripts/sra_fetch.py resolve --srr SRR1234567 --out <dir>` (pysradb → ENA metadata: ftp path + md5)
- Download: `scripts/sra_fetch.py download --srr SRR1234567 --out <dir>` — prefers ENA FASTQ; falls back to `prefetch`+`fasterq-dump` SRA direct; records which in `source`.
- **fasterq-dump scratch trap**: writes *uncompressed* FASTQ to scratch — plan ~3× final size; keep 10x technical reads in mind (they are IN the FASTQ; strip downstream, only if the consumer expects that).

### Domain 3 — `geo` (GEO + BioStudies/ArrayExpress)

- Fetch: `scripts/geo_fetch.py series --accession GSE12345 --out <dir>`
- **SuperSeries trap**: detect SuperSeries BEFORE processing (GEOparse exposes the relations field; sample list is empty or points to SubSeries). If SuperSeries → enumerate SubSeries, fetch per-SubSeries, record the split in the manifest (`source` = `geo-subseries`).
- Processed-vs-raw decision: raw (FASTQ) generally unavailable on GEO — if the platform is sequencing and raw needed, route to Domain 2 with the linked SRA accessions.

### Domain 4 — `id-mapping` + UniProtKB records (UniProt REST / Ensembl REST / BioMart)

**Tool-selection rule: BioMart for bulk ID mapping (>5K IDs), Ensembl REST for singles, UniProt for protein-centric mappings and any protein record/sequence retrieval.**

Both live in `scripts/idmap.py` (single home for UniProt/REST id work; shared store + `manifest.tsv` contract v2).

- Bulk ID map: `scripts/idmap.py biomart --ids-file ids.txt --from ensembl_gene_id --to hgnc_symbol --outdir <dir>` (pybiomart; one query for thousands — NEVER a per-ID REST loop)
- UniProt async map: `scripts/idmap.py uniprot --ids-file ids.txt --from Ensembl --to UniProtKB --outdir <dir>` — submits a job, polls until done; records the job id.
- Records for an ID list: `scripts/idmap.py uniprot-fetch --ids-file ids.txt --format fasta|tsv|json [--fields accession,protein_name,...]` → `/uniprotkb/accessions` (the list endpoint; chunked by encoded URL length, merged into ONE store file per request identity).
- Query results: `scripts/idmap.py uniprot-search --query '<UniProt query>' --format fasta|tsv|json [--limit N]` → `/uniprotkb/stream` (no pagination; `size` is ignored, so `--limit` stops the read; default 500, refuses >100000 without `--yes-large`).
- Proteome sequences: `scripts/idmap.py uniprot-proteome --upid UP000005640 --format fasta|tsv` → `/uniprotkb/stream?query=proteome:UP000005640`. Never loop per-accession for a proteome.
- Endpoint facts (verified 2026-12-02): id *lists* go to `/uniprotkb/accessions` (not a query with N `OR accession:` terms — the query endpoint caps OR conditions at 100); long `accessions=` URLs return HTTP 414 above ~7 KB encoded, hence chunking; stream handles ≤10,000,000 entries and may answer 429 under load (use pagination or retry later).
- Release scoping: `X-UniProt-Release` and `X-UniProt-Release-Date` are read from a HEAD probe and from the payload, written into the manifest `tool` column *and* into the store identity — a new release is a cache miss, never a silent stale hit. A missing `X-UniProt-Release` is a **hard failure** (no unscoped caching); a missing `X-UniProt-Release-Date` is recorded explicitly as `release-date=unknown`.
- Fail-loud set: non-200, HTML bodies, UniProt `Error messages` bodies, header-only TSV / zero FASTA records / empty JSON `results`, body shorter than `Content-Length`, record count ≠ `X-Total-Results` (on `/accessions` that header counts *accessions supplied*, so a shortfall is reported as inactive/obsolete accessions instead of a failure).
- Licence: UniProt is **CC BY 4.0** (https://www.uniprot.org/help/license) — attribute UniProt in the run report; no `--i-accept-license` gate (gating is for non-commercial licences such as MIDORI2's CC BY-NC).
- Pitfalls: UniProt REST moved endpoints + JSON schema in 2022 — old `uniprot.org/...` paths return 301/404; map IDs to *current* accessions (`UP00...` style not legacy `UniProtKB/Swiss-Prot` prose). Ask for `Accept-Encoding: identity` when a `Content-Length` check must be byte-exact (gzip is transparently inflated otherwise).

### Domain 5 — `orthologs-precomputed`

- One ortholog: use the NCBI Datasets ortholog report (`scripts/ncbi_datasets.py ortholog --gene-id <id>`) — fast, but no confidence score / tree-aware calls.
- High-quality tree-aware orthologs: OrthoDB (`scripts/orthologs_fetch.py orthodb --gene <id> --level <level>`), Ensembl Compara homology endpoint (high/low confidence), OMA, eggNOG, PANTHER — pick by taxonomic scope; OrthoDB/Compara default.
- **Boundary**: DE NOVO ortholog inference (OrthoFinder3/HOGs/species trees) is the separate `ortholog-inference` skill — call it when precomputed entries are absent or insufficient. This skill never computes orthologs.

### Domain 6 — `marker-references` (eDNA metabarcoding reference libraries)

UNITE v10.2+ via PlutoF DOI, BOLD REST per-record COI, Mitohelper Zenodo sets, SILVA/PR2/MIDORI2, DECIPHER pre-trained via **gdown-for-Drive**. Full runbook: see `run/markers-reference/SKILL.md` (routing table, license gating with `--i-accept-license`, gdown quota trap, MitoFish Sept-2025 re-organization). Curation (which URL/version/license) is delegated to nf-edna's `reference-db` catalog; this skill executes.

### Domain 7 — `taxonomy`

NCBI Datasets v2 taxonomy endpoints + Catalogue of Life XR via ChecklistBank API. Full runbook: see `run/taxonomy-backbone/SKILL.md`. **Key rule: GBIF Backbone is frozen (2023); COL XR is the default** (checklistKey `7ddf754f-d193-4cc9-b351-99906754a03b`). Never silently join backbones — fetch both when a consumer needs cross-source consistency.

## Staging the run

1. Confirm `contract.json` verdict ≥ GO-WITH-WARNINGS (else stop → `access-preflight`).
2. Classify the request into one domain; if uncertain, ask the consumer skill (or user) — never guess a source.
3. Execute the matching script; all scripts accept `--outdir` and write `manifest.tsv` (append-merge with de-dup on `(accession, source, path)`).
4. Verify: non-empty outputs, md5 recomputed, manifest complete (`qc/access-qc` does the full check — run it if >25 files or any empty file).
5. Write `run-report.md` (per-domain summary, warnings surfaced).

## Signature library

| Signature in stderr / log | Likely cause | Suggested fix |
| --- | --- | --- |
| `gdown failed ... quota` | Google Drive quota on DECIPHER trainingFiles | retry later; mirror per nf-edna reference-db; never curl Drive links |
| ChecklistBank 404 on pinned checklistKey | COL XR key rotated | re-resolve from GBIF migration docs; consumers must not hardcode the key |
| `HTTP 429 Too Many Requests` (eutils) | Anonymous rate budget exceeded (3 req/s) | Space calls ≥ 0.4 s; configure api_key for 10 req/s |
| `DBResultError: ('id not found', ...)` | Record created recently — weekly index lag | Verify via esearch `--uid` on the known UID; document in manifest |
| `WebEnv expired` | History lost (TTL ~2h) | Re-run esearch; keep batch fetches in one session |
| `urllib3.exceptions.MaxRetryError ... ensembl.org` | Ensembl REST rate limit (≥15 req/s) or Bead outage | Back off 8 s; switch bulk work to BioMart |
| `pysradb` missing metadata for SRR | Accession too new / metadata lag | Fall through to `prefetch` SRA direct (mirror order) |
| BioMart returns empty for valid IDs | Mirror outage or wrong dataset/bio mart selected | Retry other mirror (useast.ensembl.org); verify dataset name via `pybiomart` list |
| `HTTP 414 Request URI Too Long` (uniprot accessions) | `accessions=` list exceeds the URL cap (~7 KB encoded) | chunk the id list (the script does this automatically) |
| `Too many OR conditions in query. Maximum allowed is 100` | accession list sent as a query instead of `/uniprotkb/accessions` | use `uniprot-fetch`, not `uniprot-search`, for id lists |
| `truncated stream ... X-Total-Results` | interrupted stream / server-side truncation | re-run (`--refresh`); cached payloads are sidecar-verified, never truncated |

## What NOT to do

- Do not fetch records through ESearch alone (UIDs ≠ content).
- Do not loop single-ID REST calls when BioMart covers the bulk in one query.
- Do not write into a consumer's internal layout — the contract is `--outdir` + manifest only.
- Do not use retired UniProt endpoints (pre-2022 strings).
- Do not process a GEO SuperSeries as a normal series.
- Do not compute orthologs de novo here.

## Handoff

- Success → consumer skill receives `--outdir` + `manifest.tsv`; then `qc/access-qc` (mandatory for >25 files), else direct handoff.
- Failure → `debug/access-debug` with the stderr signature.