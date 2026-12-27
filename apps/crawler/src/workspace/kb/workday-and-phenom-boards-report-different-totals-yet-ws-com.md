---
step: verify
symptom: Workday and Phenom boards report different totals yet ws compare-boards reports no overlap because domains and URL identities differ.
tags: ['workday', 'phenom', 'overlap', 'requisition-id', 'sitemap']
---
# Workday and Phenom boards report different totals yet ws compare-boards reports no overlap because domains and URL identities differ.

## Problem
Workday and Phenom boards report different totals yet ws compare-boards reports no overlap because domains and URL identities differ.

## Solution
Compare complete upstream requisition IDs before pruning or retaining both sources. For Lineage, Workday292 and Phenom317 shared290 R IDs;2 R jobs were Workday-only and27 P CRM jobs Phenom-only. Keep full Workday plus sitemap url_filter /job/P-[0-9]+(?:/|$). Validate the subset using paginated phenom_canvas totalHits and raw embedded jobId/source; source CRM confirmed for P postings. URL-only artifacts retain only100 samples, so use a bounded direct API replay with rich title and requisition metadata for a complete comparison, then reject that comparison config.
