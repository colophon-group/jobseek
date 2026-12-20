---
type: case-study
company: zimmer-biomet
monitor: sitemap
scraper: embedded
summary: "Keep the existing official sitemap for discovery and read job details from the Phenom page's embedded job object."
tags: ['phenom', 'embedded', 'json-ld', 'locations', 'employment-type']
---
# Zimmer Biomet career details

The existing sitemap returned 380 unique job URLs on December 3, 2026, including 28 Unicode paths. Keep the same sitemap and job URL filter.

The embedded `phApp.ddo` job detail exposes the full description, hiring type, work mode, date and locations. For Japanese roles, use the source's standardized city and country because the raw location can contain codes and the standardized region can be incorrect. Preserve the full source location for other countries.

The native Go scraper returned a title, substantive description, location, employment type and work mode in all six sampled postings.
