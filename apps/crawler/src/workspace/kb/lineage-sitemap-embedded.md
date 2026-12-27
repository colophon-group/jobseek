---
type: case-study
company: lineage
monitor: sitemap
scraper: embedded
summary: "Combine full292-job global Workday tenant with27 distinct Phenom CRM P requisitions;317-job Phenom list shares290 R IDs, so partition its sitemap by P IDs and preserve2 Workday-only jobs. Static embedded detail data avoids misleading JSON-LD remote flags and escaped descriptions."
tags: ['workday', 'phenom', 'crm', 'overlap', 'multinational']
---
# Lineage — Combine full292-job global Workday tenant with27 distinct Phenom CRM P requisitions;317-job Phenom list shares290 R IDs, so partition its sitemap by P IDs and preserve2 Workday-only jobs. Static embedded detail data avoids misleading JSON-LD remote flags and escaped descriptions.

## Setup
- Monitor: sitemap
- Scraper: embedded

## Key decisions
- The official US and European sites link to a central Phenom portal. Its regional pages are filtered views; the US driver link is an application form without a separate verified listing inventory.
- Workday listed 292 requisitions. Both the Phenom sitemap and fully paginated `phenom_canvas` data listed 317: 290 shared Workday R requisitions and 27 additional CRM P requisitions. Workday also retained R0110165 and R0111322, which were absent from Phenom. Retaining full Workday plus only the Phenom P namespace yields 319 distinct postings.
- Compare complete requisition IDs rather than relying solely on `ws compare-boards`: different domains and URL formats hid the original overlap. URL-only monitor artifacts save only the first 100 URLs; a temporary direct Workday API replay with rich title/requisition metadata preserved all 292 for comparison. Reject that comparison config after using it.
- The Phenom API sniffer selected 13 header menu links, not jobs. Nextdata with `source=phenom_canvas` and `path=eagerLoadRefineSearch.data.jobs` successfully paginated all 317, but the filtered sitemap costs less and supplies canonical detail URLs.
- Use Workday's dedicated detail API. Its JSON-LD alternative incorrectly marked onsite warehouse roles TELECOMMUTE and flattened description HTML. For Phenom CRM jobs, use original `phApp.ddo` detail data; JSON-LD had escaped HTML and older metadata. Preserve original descriptions instead of provider `ml_*` summaries.
- Verified ten P postings spanning Poland, Denmark, Belgium and the Netherlands: all had clean titles, substantive HTML descriptions, locations, employment types and dates. Five provided a workplace type; five had null source values. Two explicit Workday-only jobs also returned full details. All final requests use static HTTP/API access.

## Config

Workday board: `https://onelineage.wd1.myworkdayjobs.com/external`

```json
{"monitor_type":"workday","monitor_config":{"company":"onelineage","wd_instance":"wd1","site":"external"},"scraper_type":"workday","scraper_config":{}}
```

Additional Phenom CRM board: `https://careers.onelineage.com/us/en/search-results`

```json
{
  "monitor_type": "sitemap",
  "monitor_config": {
    "sitemap_url": "https://careers.onelineage.com/us/en/search-results/sitemap.xml",
    "url_filter": "/job/P-[0-9]+(?:/|$)"
  },
  "scraper_type": "embedded",
  "scraper_config": {
    "variable": "phApp.ddo",
    "path": "jobDetail.data.job",
    "fields": {
      "title": "title",
      "description": {"path": "description", "html_unescape": true},
      "locations": "multi_location[].location",
      "employment_type": {"path": "type", "map": {"Full Time": "full_time", "Part Time": "part_time"}},
      "date_posted": "postedDate",
      "job_location_type": {"path": "locationType", "map": {"hybrid": "hybrid", "onsite": "onsite", "remote": "remote"}},
      "metadata.requisition_id": "jobId",
      "metadata.source": "source"
    }
  }
}
```

The P namespace partition is evidence-based for this tenant, not a geographic filter. Recheck source identities if Lineage changes its requisition namespaces or ATS integration.
