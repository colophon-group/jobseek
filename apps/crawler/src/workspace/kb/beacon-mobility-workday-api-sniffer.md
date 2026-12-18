---
type: case-study
company: beacon-mobility
monitor: workday
scraper: api_sniffer
summary: "Single-site Workday configuration restores 397 jobs; country descriptors avoid internal location labels while preserving full HTML and explicit remote status."
tags: ['workday', 'single-site', 'locations', 'country', 'detail-api']
---
# Beacon Mobility — complete single-site inventory and country locations

## Setup
- Monitor: workday
- Scraper: api_sniffer

## Key decisions
- The official careers page and subsidiary hiring links use the same unfiltered `beaconmobilitycareers` Workday site. Subsidiary links with `hiringCompany` filters are subsets. Discovery found no additional distinct live board.
- The default all-sites monitor returned 73 jobs, although the native probe reported 397. Setting `all_sites:false` returned all 397 jobs, close to the issue's 395-job estimate. The aggregation cause was not diagnosed. Recheck official board completeness before applying this workaround to another tenant.
- Native details and JSON-LD both exposed internal location labels, including `Fifth Ave`; JSON-LD also lost HTML structure. The HTTP detail API retained full HTML and supplied a truthful country descriptor. Geography is deliberately country-level; original labels remain in metadata.
- Ten random details passed title, description, country, employment type and posting date checks. Targeted samples covered the internal-label case and HR Operations Specialist `REQ-2026-4654`, whose explicit `Remote` value maps to `remote`. Missing work-mode values remain absent.
- Sources: https://gobeacon.com/careers/ and https://gobeacon.com/companies/. Verification date: 2026-12-18.

## Config
Monitor:

```json
{"company":"gobeacon","wd_instance":"wd1","site":"beaconmobilitycareers","all_sites":false}
```

Scraper (HTTP mode, no browser):

```json
{
  "api_url": "https://gobeacon.wd1.myworkdayjobs.com/wday/cxs/gobeacon/beaconmobilitycareers/job/{job_path}",
  "url_pattern": "/job/(?P<job_path>.+)$",
  "json_path": "jobPostingInfo",
  "fields": {
    "title": "title",
    "description": "jobDescription",
    "locations": "country.descriptor || jobRequisitionLocation.country.descriptor",
    "employment_type": {"path":"timeType","map":{"Full time":"full_time","Part time":"part_time"}},
    "date_posted": "startDate",
    "job_location_type": {"path":"remoteType","map":{"Onsite":"onsite","Hybrid":"hybrid","Remote":"remote"}},
    "metadata.jobReqId": "jobReqId",
    "metadata.source_location": "location",
    "metadata.additionalLocations": "additionalLocations",
    "metadata.location_details": "jobRequisitionLocation",
    "metadata.country": "country",
    "metadata.remoteType": "remoteType"
  }
}
```
