---
type: case-study
company: procom
monitor: api_sniffer
scraper: skip
summary: "Replay GorillaWorks public job API with pagination and UUID detail links to preserve jobs with shared or missing slugs."
tags: ['gorillaworks', 'clientconnections', 'api-replay', 'uuid', 'slug-collision']
---
# Procom — GorillaWorks public API and stable job identity

## Setup
- Monitor: api_sniffer
- Scraper: skip

## Key decisions

- The official US, Canadian English, and Canadian French sites link to the same unfiltered MyProcom portal. Internal-team and Flextrack portals share job IDs and descriptions with it and were excluded as subsets.
- The API returned 267 unique job IDs. Using upstream slugs emitted only 263 URLs because slugs were shared or missing. The public frontend explicitly supports UUID detail routes: its UUID branch queries the same public API with an exact `id` filter. Three detail requests returned the requested IDs and correct titles, including separate US/Canada roles sharing one slug and a Project Manager with no slug.
- Automatic browser API capture selected unrelated `Resource not found` JSON for both canonical slug controls and UUID controls. Nonempty extracted fields alone did not establish route validity. Direct HTTP list and exact-ID detail responses supplied the discriminating evidence.
- The filtered sitemap exposed 264 job URLs; static JSON-LD extracted no required fields. The selected direct API monitor returned all 267 records in about 1.4 seconds without browser rendering or a detail scraper.
- Final coverage: 267 titles, descriptions, and employment types; 263 locations; 266 work arrangements; 248 posting dates. Four onsite records have no structured geography upstream. Three remote records fall back from an empty city to their country. Region and country remain in metadata; no location defaults were invented.
- All 53 `Permanent` records also had source position status `Full-time`; these map to `full_time`. The 213 contract and one contract-to-hire record map to `contract`, while original values remain in metadata. Compensation fields included placeholders and undisclosed amounts and were not treated as published salary.
- Two distinct published SmartRecruiters tenants were retained with explicit legacy-date notes: 387 Consultants Group and 222 Procom Services records, sampled dates in 2015–2016. Full list comparison found 19 shared title/city/country identities, a partial overlap rather than a mirror or subset. These counts do not establish fresh vacancies.

## Config

Board: `https://myprocom-portal.procomservices.com/jobs`. Scraper: `skip`.

```json
{
  "api_url": "https://job-api.gorillaworks.io/ContractorJob",
  "method": "GET",
  "json_path": "jobs",
  "total_path": "count",
  "browser": false,
  "params": {
    "siteConfigurationId": "e6816d6b-6a61-425b-85a5-3582195d3ada",
    "SearchQuery": "search=*&$filter=IsDeleted eq false and IsOpen eq true and IsPublic eq true and ShowJobInVendorHub eq true&$orderby=DatePublishedOn desc&$top=1000&$skip=0&$count=true&searchMode=all&queryType=full&speller=lexicon&queryLanguage=en-us"
  },
  "pagination": {
    "param_name": "SearchQuery",
    "style": "offset",
    "start_value": 0,
    "increment": 1000,
    "location": "query",
    "value_template": "search=*&$filter=IsDeleted eq false and IsOpen eq true and IsPublic eq true and ShowJobInVendorHub eq true&$orderby=DatePublishedOn desc&$top=1000&$skip={value}&$count=true&searchMode=all&queryType=full&speller=lexicon&queryLanguage=en-us"
  },
  "url_template": "https://myprocom-portal.procomservices.com/jobs/{id}",
  "fields": {
    "title": "title",
    "description": "description",
    "employment_type": {
      "path": "employmentType",
      "map": {
        "Contract": "contract",
        "ContractToHire": "contract",
        "Permanent": "full_time"
      }
    },
    "date_posted": "datePosted",
    "locations": "city || country",
    "job_location_type": {
      "path": "workplaceTypeCodes[0]",
      "map": {
        "Hybrid": "hybrid",
        "Remote": "remote",
        "Onsite": "onsite",
        "OnSite": "onsite",
        "On-site": "onsite"
      }
    },
    "metadata.provider_id": "id",
    "metadata.region": "state",
    "metadata.country": "country",
    "metadata.source_employment_type": "employmentType",
    "metadata.position_status": "jobPositionStatusCode"
  },
  "request_headers": {
    "accept": "application/json, text/plain, */*",
    "portal-locale": "en-CA"
  }
}
```
