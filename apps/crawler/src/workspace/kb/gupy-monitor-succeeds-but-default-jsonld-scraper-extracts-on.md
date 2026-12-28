---
step: scraper
symptom: Gupy monitor succeeds but default JSON-LD scraper extracts only Google-indexed postings; Solar Coca-Cola sample returned required fields for 4 of 10 jobs.
tags: ['gupy', 'nextdata', 'json-ld', 'partial-extraction']
---
# Gupy monitor succeeds but default JSON-LD scraper extracts only Google-indexed postings; Solar Coca-Cola sample returned required fields for 4 of 10 jobs.

## Problem
Gupy monitor succeeds but default JSON-LD scraper extracts only Google-indexed postings; Solar Coca-Cola sample returned required fields for 4 of 10 jobs.

## Solution
Inspect saved job-page NextData. props.pageProps.job contains full data even when isJobPostedOnGoogle=false and JSON-LD is absent. Use nextdata scraper; combine description, responsibilities, prerequisites and relevantExperiences for full role content, map locations from addressLine, normalize jobType and workplaceType explicitly, and map publishedAt plus registerEndDate (application deadline). Do not use expiresAt blindly: observed Google expiry metadata predates still-open applications. Preserve apprentice/talent-pool labels as metadata instead of guessing hours; keep HTML requirements in description rather than plain-text list fields. Verified 20 of 20 sampled postings across two Solar tenants.
