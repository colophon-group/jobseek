---
step: scraper
symptom: TalentLyft JobPosting JSON embeds escaped HTML; generic JSON-LD returns encoded descriptions, while a visible description selector includes an application button.
tags: ['talentlyft', 'embedded', 'json-ld', 'html-entities', 'description', 'locations']
---
# TalentLyft JobPosting JSON embeds escaped HTML; generic JSON-LD returns encoded descriptions, while a visible description selector includes an application button.

## Problem
TalentLyft JobPosting JSON embeds escaped HTML; generic JSON-LD returns encoded descriptions, while a visible description selector includes an application button.

## Solution
After inspecting the source, use embedded with a narrow application/ld+json script pattern and html_unescape field specs for title, description and assembled address. Map schema employment values to canonical values, preserve original employment type in metadata for Intern inference, retain dates, and map hybrid only from an explicit source marker. Validate accented city names as well as descriptions. Confirm sitemap URLs and live detail pages; an evergreen application is not a specific vacancy.
