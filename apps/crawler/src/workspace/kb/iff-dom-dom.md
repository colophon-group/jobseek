---
type: case-study
company: iff
monitor: dom
scraper: dom
summary: "IFF combines global Workday with complementary Leagel and Japanese boards; fragment-aware listing discovery avoids archived sitemap roles."
tags: ['workday', 'multi-board', 'subsidiaries', 'fragments', 'en-gage', 'leagel']
---
# IFF — Global ATS and complementary local boards

## Setup

- Issue: #9965; verified 2026-12-12.
- Global: https://iff.wd5.myworkdayjobs.com/iff_careers — native Workday monitor and detail scraper, 318 current requisitions.
- Leagel: https://www.leagel.com/contatti/lavora-con-noi/ — static DOM monitor and scraper, two current roles.
- Japan: https://en-gage.net/iffjapan_career/ — static DOM monitor and scraper, two current roles.

## Key decisions

- IFF's official careers page links the global tenant. Repeated complete scans returned 318 jobs, compared with the historical inventory estimate of 395. The final random detail sample passed 10/10 titles, descriptions and locations, with employment type, work mode and posting date.
- Workday JSON-LD returned additional expiry dates but incorrectly labelled known onsite roles `TELECOMMUTE` and repeated countries in addresses. The provider API supplied cleaner work modes and structured HTML.
- Leagel's current listing links contain `#job`. A filter anchored before fragments found zero roles despite successful page fetches. A fragment-aware filter and `a[rel=bookmark]` found both current roles in about 0.3 seconds. Its sitemap also contained an unlisted third sales page, so sitemap discovery was rejected.
- Scope Leagel extraction to the role column. Extract each location from its own description: San Marino for Gelatiere, and Venezia, Padova e Vicenza for the sales agent. Both complete descriptions passed local checks.
- Danisco Germany's four apprenticeships match Workday requisitions R23664, R23665, R23667 and R23668. Its remaining Laboratory Assistant listing links R21236, whose detail API returned the provider's gone code S22. The redundant local board was removed.
- The Japanese employer portal serves local applicants and adds an EHS & Facility Manager role; its QC Analyst overlaps Workday R23457. URL comparison alone cannot detect this cross-platform overlap. The Japanese portal preserves all eight role sections and explicit Gotemba addresses. Its last-updated date is not a posting date, and contradictory QC salary ranges remain in description HTML and `metadata.salary_text` instead of an invented structured salary.
- The resolver host lacked the native DOM parser executable. Local DOM checks used only the reference selector documented in `go/dom-detail/README.md`; no environment override was persisted. These checks do not claim installed native parser verification.

## Config

Leagel monitor:

```json
{"render":false,"link_selector":"a[rel=bookmark]","url_filter":"^https?://(?:www[.])?leagel[.]com/contatti/lavora-con-noi/[^/?#]+/?(?:[?#].*)?$"}
```

Leagel scraper:

```json
{"render":false,"scope":"div.col-lg-5.col-lg-offset-1","steps":[{"tag":"h3","field":"title"},{"tag":"h3","from":0,"offset":1,"field":"description","to_end":true,"html":true},{"tag":"p","from":0,"match_regex":"(?i)(?:sede di lavoro|nelle zone di)","regex":"(San Marino|Venezia, Padova e Vicenza)","field":"locations"}]}
```

Japan monitor:

```json
{"render":false,"url_filter":"^https?://(?:www[.])?en-gage[.]net/iffjapan_career/work_[0-9]+/?(?:[?#].*)?$"}
```

Japan uses scope `#container`, the first `div.text` as title with decoration after `◆` or `★` removed, and the complete HTML from the `仕事内容` heading up to `p.btnArea__text`. The `勤務地` section supplies each address; `正社員` supplies the source employment type. The final exact scraper steps are in `data/boards.csv` for `iff-careers-japan`.

The global Workday configuration is derived from its board URL; default all-site discovery identified one tenant site. Temporary filtered monitors used for overlap investigation were rejected before submission.
