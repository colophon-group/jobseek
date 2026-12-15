---
step: test_config
symptom: Appalachian Regional Healthcare iCIMS JSON-LD reports datePosted and validThrough relative to each fetch, and OTHER for many employmentType values.
tags: ['icims', 'embedded', 'json-ld', 'dates', 'employment-type']
---
# Appalachian Regional Healthcare iCIMS JSON-LD reports datePosted and validThrough relative to each fetch, and OTHER for many employmentType values.

## Problem
Appalachian Regional Healthcare iCIMS JSON-LD reports datePosted and validThrough relative to each fetch, and OTHER for many employmentType values.

## Solution
Repeat the same detail URL to check timestamp stability: Nursing Assistant 42684 changed datePosted from 2024-12-15T17:26:11 to 2024-12-15T17:27:57 while validThrough also advanced. Use embedded scraper on the same application/ld+json script to preserve title, HTML description and all jobLocation address entries, normalize recognized employmentType values (PART_TIME to part_time), and omit request-relative dates and uninformative OTHER. Verify a multi-location posting and a recognized part-time posting. The separate physician HireControl board has stable dates and can retain JSON-LD dates.
