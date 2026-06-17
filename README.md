# hr-mcp

**Scholarly talent sourcing from public research data.** Give it a research /
therapeutic topic; it returns a ranked list of recruitable scientists — each
with a **resolved current employer**, academic strength, funding & clinical
signals, and (when the paper makes it public) a contact email.

It chains official, public scholarly APIs into one pipeline that turns a
*paper byline* (or a *self-declared expertise*) into a *real person you can reach*:

```
OpenAlex  (high-cited papers → authors → h-index, recent activity, affiliation history)
   │
   ├─► ORCID            unique-identity disambiguation + CURRENT employer / role / since-year
   ├─► Europe PMC       corresponding-author email (when the paper publishes one)
   ├─► NIH RePORTER     active-grant $ signal (funded = live lab)
   └─► ClinicalTrials.gov   trial PI / competitor-employed clinicians
        │
        ▼
   de-duplicate → score → rank → console table + JSON dossier
        ▲
        │
ORCID people-search  ── a complementary, people-first channel (non-paper) ──┘
   (find people who *declare* the field as a keyword and/or work at a target
    company, then reverse-look up OpenAlex for h-index — surfaces strong
    industry candidates whose papers aren't highly cited)
```

No third-party dependencies — pure Python standard library. One file does the work.

---

## Why these sources

| Source | Signal it adds | Key needed |
|---|---|---|
| **OpenAlex** | recent high-cited works, author h-index / i10, 2-year activity, affiliation history | no (polite-pool `mailto`) |
| **ORCID** (public API) | the disambiguation primary key **and** current employer + role + start year + career history | no |
| **Europe PMC** | corresponding-author email embedded in affiliation text | no |
| **NIH RePORTER** | active research grants ($ amount + PI + org) — a live, funded lab | no |
| **ClinicalTrials.gov** v2 | trial principal investigators & sponsors (surfaces *industry-employed* clinicians) | no |
| **ORCID expanded-search** | *people-first* channel: find researchers who declare the field as a keyword and/or work at a target company — independent of paper citations | no |
| **GitHub** user search | *people-first* channel for computational / AI-pharma / bioinformatics roles: tool authors with company, location, followers, bio | optional `GITHUB_TOKEN` (raises rate limit) |

ORCID is the linchpin: it both **disambiguates** a byline into one real person
and reports where they work **now** (paper affiliations are only current as of
publication). The entry points are complementary: the **paper channel** finds
authors of high-cited works; the **ORCID people channel** finds people who
*self-declare* the expertise (or sit at a named competitor) even when their
papers aren't highly cited; the **GitHub channel** finds the engineers behind
computational tools. Hits are merged and de-duplicated by ORCID / OpenAlex id /
name.

### Deep-link search URLs (the "last mile")

For every candidate the tool also emits ready-to-click **search links** —
LinkedIn, Google, Google Scholar, 脉脉 (Maimai), 猎聘 (Liepin), BOSS 直聘
(Zhipin) — pre-filled with `name + current employer`. **The tool fetches
nothing from these sites**; it just turns each candidate into a row of buttons a
human opens to verify. Zero scraping, zero risk.

---

## Install

```bash
git clone git@github.com:MCPServings/hr-mcp.git
cd hr-mcp
pip install -e .          # optional; or just run the file directly
```

Runs on Python 3.9+. Nothing to install beyond the standard library.

---

## Usage

```bash
# as an installed console script
hr-mcp "antibody drug conjugate linker payload" \
    --from-year 2023 --min-cites 30 --max-papers 40 \
    --seniority junior --top 20 --json adc.json

# or without installing
python -m hr_mcp "KRAS G12C inhibitor covalent" --seniority senior --top 10
python hr_mcp/sourcing.py "GLP-1 receptor agonist obesity" --top 15

# mine a specific competitor's bench scientists (people-first channel)
python -m hr_mcp "antibody drug conjugate" --seniority senior \
    --people-affiliation "Genentech" --people-max 40 --top 25
```

### Options

| Flag | Default | Meaning |
|---|---|---|
| `query` | — | topic keywords, e.g. `"antibody drug conjugate linker"` |
| `--from-year` | `2023` | only papers published on/after this year |
| `--min-cites` | `30` | minimum citation count for a seed paper |
| `--max-papers` | `25` | how many top-cited papers to expand into authors |
| `--max-authors` | `30` | skip papers with more authors than this (drops guidelines / consortia) |
| `--seniority` | `junior` | `junior` down-weights very high h-index (easier to hire); `senior` gives PIs / last-authors full weight |
| `--shortlist` | `40` | how many candidates get the expensive ORCID + email enrichment |
| `--top` | `20` | how many to print to the console |
| `--json FILE` | — | write the full dossier (all shortlisted candidates) to JSON |
| `--people` / `--no-people` | on | also run the ORCID people-search channel (non-paper) |
| `--people-keywords` | = `query` | comma-separated keywords for ORCID people-search |
| `--people-affiliation` | — | restrict ORCID people-search to an org (e.g. `Genentech`) to mine a competitor |
| `--people-max` | `40` | how many people to pull from ORCID search |
| `--github` / `--no-github` | off | also run the GitHub user-search channel (computational/bioinformatics) |
| `--github-keywords` | = `query` | keywords for GitHub search (a single distinctive tool/term works best) |
| `--github-location` | — | restrict GitHub users to a location (e.g. `Boston`) |
| `--github-max` | `15` | how many GitHub users to pull |
| `--mailto` | `research@example.org` | contact address for the OpenAlex polite pool |

### Ranking

A composite score (not raw citations) favours people who are **actually doing
the work now**, not survey authors:

- paper influence — `log(best paper citations)`
- contribution — first/last author weighted over middle; `senior` mode gives
  last-author (PI) full weight
- recent activity — OpenAlex 2-year mean citedness (gated on a real publication record)
- topic depth — number of on-topic hits
- seniority fit — `junior` penalises h-index above ~40
- self-declared expertise — ORCID keyword match (people-first channel)
- bonuses — active grant, clinical-PI role, industry employment, known current employer, public email

Each candidate is tagged with its origin channel(s) — `src:paper`,
`src:orcid-people`, or `src:paper+orcid-people` when both agree.

---

## Output

Console rows plus an optional JSON dossier. Each candidate carries:

- **identity** — name, OpenAlex id, ORCID
- **whereabouts** — current employer / role / since-year, full employment history, affiliation history, `is_industry`
- **academic** — h-index, i10, total citations, works count, 2-year activity
- **contribution** — best author position, on-topic papers (title / year / cites / DOI / PMID)
- **signals** — grants (amount / org / title), trials (NCT / role / sponsor)
- **contact** — email when public
- **score** + **flags** (`funded`, `clinical-PI`, `industry`)

---

## Notes & caveats

- **Relevance** comes from OpenAlex `title_and_abstract.search` (not the broad
  `search` param) so seed papers are *about* the topic rather than reviews that
  merely mention it.
- **Email coverage is partial** — high-impact oncology journals usually do not
  expose corresponding emails through Europe PMC; medicinal-chemistry journals
  often do.
- **Disambiguation** leans on ORCID. Authors without an ORCID fall back to
  OpenAlex's own author clustering, which can occasionally merge namesakes —
  treat low-confidence rows as leads, not facts.
- **Current-employer coverage** depends on researchers filling in ORCID
  employment; when absent, the most recent paper / grant affiliation is used.

Uses only public scholarly data through official APIs (standard recruiter
sourcing). No scraping of private profiles.

---

## Roadmap

- MCP server wrapper (FastMCP) to expose `find_candidates` / `expand_paper_authors`
  as remote tools, alongside the sibling `paper-mcp`.
- Optional sources: PatentsView / Lens (inventors), bioRxiv/medRxiv (preprints),
  Semantic Scholar (citation-graph cross-check).
- CSV / spreadsheet export.

---

## License

MIT © MCPServings. See [LICENSE](LICENSE).
