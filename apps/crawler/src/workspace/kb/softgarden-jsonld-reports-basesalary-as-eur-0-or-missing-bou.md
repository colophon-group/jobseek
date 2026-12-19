---
step: configure
symptom: Softgarden JSON-LD reports baseSalary as EUR 0 or missing bounds and employmentType OTHER, inflating optional field coverage; regional roles may expose only one structured location.
tags: ['softgarden', 'json-ld', 'embedded', 'salary', 'employment-type', 'locations']
---
# Softgarden JSON-LD reports baseSalary as EUR 0 or missing bounds and employmentType OTHER, inflating optional field coverage; regional roles may expose only one structured location.

## Problem
Softgarden JSON-LD reports baseSalary as EUR 0 or missing bounds and employmentType OTHER, inflating optional field coverage; regional roles may expose only one structured location.

## Solution
Verify the raw JobPosting fields against visible role content. On KIND, native softgarden monitor found 623 jobs, and an embedded scraper reading the same application/ld+json object preserved complete HTML descriptions and dates while omitting unusable salary and mapping only known employment enums. Use to_array(jobLocation) plus map/join over nonempty address components for object/array compatibility; normalize employmentType arrays and leave OTHER missing. Test apprenticeships, full-time, part-time, country-only and travelling roles. Record that additional travelling locations can remain in HTML/description even when JSON-LD only includes the primary city; do not infer missing values.
