---
step: configure
symptom: Lineage Phenom JSON-LD preserves escaped HTML literals and outdated metadata; Workday JSON-LD marks onsite forklift and refrigeration roles TELECOMMUTE.
tags: ['workday', 'phenom', 'json-ld', 'embedded', 'description', 'remote']
---
# Lineage Phenom JSON-LD preserves escaped HTML literals and outdated metadata; Workday JSON-LD marks onsite forklift and refrigeration roles TELECOMMUTE.

## Problem
Lineage Phenom JSON-LD preserves escaped HTML literals and outdated metadata; Workday JSON-LD marks onsite forklift and refrigeration roles TELECOMMUTE.

## Solution
Prefer provider-specific workday detail API for Workday URLs. For Phenom CRM pages, static embedded variable phApp.ddo at path jobDetail.data.job provides full HTML description, multi_location[].location, type mapped Full Time/Part Time to full_time/part_time, postedDate, locationType mapped hybrid/onsite/remote, and jobId/source metadata. Use description html_unescape when needed. Some CRM jobs have locationType=null: leave missing rather than infer a constant. Avoid substituting Phenom ml_* summaries for the original role description.
