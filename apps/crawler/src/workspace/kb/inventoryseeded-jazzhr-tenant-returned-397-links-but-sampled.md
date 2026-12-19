---
step: pre_verify
symptom: Inventory-seeded JazzHR tenant returned 397 links but sampled postings were generic tests despite matching company name
tags: ['jazzhr', 'inventory', 'test-data', 'greenhouse', 'identity']
---
# Inventory-seeded JazzHR tenant returned 397 links but sampled postings were generic tests despite matching company name

## Problem
Inventory-seeded JazzHR tenant returned 397 links but sampled postings were generic tests despite matching company name

## Solution
Validate source semantics and official careers provenance before retaining inventory seeds. ZoomInfo JazzHR samples Administrative Asst., Agricultural Scientist and Astronomer each had description test, Multiple Countries location and Student (High School) seniority. Official careers and FAQ identify centralized Greenhouse with 89 substantive jobs. Exclude test inventory; retain verified official board even when URL-overlap comparison reports independence.
