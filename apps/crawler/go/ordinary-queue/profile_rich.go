package queue

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	apisniffer "github.com/colophon-group/jobseek/apps/crawler/go/api-sniffer-monitor"
	dom "github.com/colophon-group/jobseek/apps/crawler/go/dom-detail"
	oracle "github.com/colophon-group/jobseek/apps/crawler/go/oracle-hcm"
	"net/url"
	"regexp"
	"sort"
	"strings"
)

var gemURLToken = regexp.MustCompile(`jobs\.gem\.com/([\pL\pN_-]+)`)
var ashbyURLToken = regexp.MustCompile(`jobs\.ashbyhq\.com/([\pL\pN_-]+)`)
var leverURLToken = regexp.MustCompile(`jobs\.(?:eu\.)?lever\.co/([\pL\pN_-]+)`)
var leverEURegion = regexp.MustCompile(`(?:api|jobs)\.eu\.lever\.co/`)
var leverPostingID = regexp.MustCompile(`^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
var richProviderToken = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_. -]{0,127}$`)

func leverBlankPostingExclusions(raw json.RawMessage) (string, error) {
	if len(raw) == 0 {
		return "", nil
	}
	var ids []string
	if json.Unmarshal(raw, &ids) != nil || ids == nil || len(ids) > 100 {
		return "", ErrUnsupportedProfile
	}
	seen := map[string]bool{}
	for _, id := range ids {
		if !leverPostingID.MatchString(id) || seen[id] {
			return "", ErrUnsupportedProfile
		}
		seen[id] = true
	}
	sort.Strings(ids)
	return strings.Join(ids, ","), nil
}

func richProfileMetadata(config map[string]string) (map[string]json.RawMessage, error) {
	if config["crawler_type"] == "greenhouse" {
		return profileMetadata(config["metadata"])
	}
	allowed := make(map[string]bool, len(greenhouseMetadataFields)+4)
	for key, value := range greenhouseMetadataFields {
		allowed[key] = value
	}
	switch config["crawler_type"] {
	case "brassring":
		for _, key := range []string{"partner_id", "site_id", "wait", "timeout", "proxy", "stealth", "persistent_context", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "njoyn":
		for _, key := range []string{"wait", "timeout", "proxy", "stealth", "persistent_context", "channel", "headless", "page_wait_ms", "page_change_timeout_ms", "max_pages", "snapshot_attempts", "transport_attempts", "direct_fallback_on_origin_block", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "amazon":
		for _, key := range []string{"country", "category", "business_category", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "talemetry":
		for _, key := range []string{"proxy", "transport", "page_max_chars", "max_pages", "rescrape_policy", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "prospective":
		for _, key := range []string{"medium_id", "filters", "application_identity", "rescrape_policy", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "kipt":
		for _, key := range []string{"max_age_days", "default_location", "rescrape_policy", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "infor":
		for _, key := range []string{"origin", "dataarea", "job_board", "hr_organization", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "peoplesoft":
		for _, key := range []string{"delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "papa_johns":
		for _, key := range []string{"proxy", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "unisante":
		for _, key := range []string{"identity_migration", "_identity_migration_receipt", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "johdi", "jobdiva", "headhunter":
		for _, key := range []string{"company_key", "flow", "locale", "token", "employer_id", "host", "proxy", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "candidatus":
		for _, key := range []string{"max_jobs", "wait", "timeout", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "accenture":
		for _, key := range []string{"country", "language", "site", "endpoint", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "darwinbox", "bytedance":
		for _, key := range []string{"host", "company_id", "wait", "timeout", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "curately", "inploi", "jobconvo":
		for _, key := range []string{"short_name", "client_id", "days_back", "currency", "salary_unit", "language", "snapshot_attempts", "semantic_zero_attempts", "api_key", "segment_id", "page_size", "job_url_template", "search_url", "jobs", "listing_url", "locale", "career_page", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "pageup", "infoniqa", "keka", "turbohire":
		for _, key := range []string{"instance", "source_pointer", "locale", "listing_url", "employer_name", "tenant", "portal", "identifier", "org_id", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "paynet", "nowhiring", "fenbi", "wecruit":
		for _, key := range []string{"slug", "kind", "suite_key", "api_origin", "recruit_types", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "jobbank104", "cnstaff", "seamlesshiring", "jarvi", "job51":
		for _, key := range []string{"token", "origin", "tenant", "proxy", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
		if config["crawler_type"] == "jarvi" {
			allowed["public_api_key"], allowed["currency"] = true, true
		}
		if config["crawler_type"] == "job51" {
			allowed["ctmid"] = true
		}
	case "linkedin":
		for _, key := range []string{"company_id", "company_ids", "company_slug", "keywords", "canonical_numeric_job_urls", "source_ownership_excluded_country_codes", "job_filter", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "taleo":
		for _, key := range []string{"host", "partition", "org", "cws", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "practicematch":
		for _, key := range []string{"proxy", "max_pages", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "jobstreet":
		for _, key := range []string{"host", "company_id", "organisation_id", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "seek", "avature":
		for _, key := range []string{"host", "advertiser_id", "listing_url", "portal_id", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "unifr":
		for _, key := range []string{"source", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "notion":
		for _, key := range []string{"include_nested", "collection_index", "url_filter", "title_exclude", "property_filter", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "umantis":
		for _, key := range []string{"_identity_migration_receipt", "customer_id", "region", "cname", "listing_path", "strict_listing_contract", "expected_employer", "employer_field_id", "empty_state_text", "proxy", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "intervieweb", "typify", "universia", "talentreef":
		for _, key := range []string{"provider", "api_url", "board_id", "language", "alias", "locale", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "talentbrew":
		for _, key := range []string{"sitemap_url", "max_pages", "page_max_chars", "ajax_page_size", "page_size", "records_per_page", "ajax", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "dayforce":
		for _, key := range []string{"tenant", "portal", "offset_overlap", "proxy", "render", "skip_ssl", "ssl_verify", "actions", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "beehire", "hirehive", "welcometothejungle", "computrabajo", "ycombinator", "earcu", "cvwarehouse", "woowa", "deel", "hibob", "traffit", "manatal", "hrmos", "recruiterbox", "jobs_ch", "adp", "cornerstone", "paylocity", "softgarden", "ukg", "bamboohr", "recruiter_co_kr", "comeet", "jobvite", "paycom", "rippling":
		for _, key := range []string{"defaults", "organization_slug", "variant", "feed_url", "section", "jobs", "org_id", "origin", "cid", "cc_id", "ccId", "lang", "locale", "portal", "document_company_id", "site_id", "corp", "domain", "company_id", "company", "slug", "job_url_pattern", "host", "tenant", "board_id", "boardID", "listing_url", "description_include_regex", "include_closed", "proxy", "render", "skip_ssl", "ssl_verify", "actions", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "mokahr", "almacareer", "eightfold":
		for _, key := range []string{"org_id", "site_id", "locale", "partitions", "country", "slug", "host", "widget_id", "api_key", "detail_path", "pcsx_watermark", "pcsx_force_full_crawl", "sitemap_url", "url_filter", "url_transform", "url", "proxy", "render", "skip_ssl", "ssl_verify", "actions", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "inline":
		for _, key := range inlineMetadataKeys {
			allowed[key] = true
		}
	case "beisen":
		for _, key := range []string{"tenant", "variant", "portal_id", "tenant_id", "listing_path", "legacy_template", "proxy", "render", "skip_ssl", "ssl_verify", "actions"} {
			allowed[key] = true
		}
	case "nextdata":
		for _, key := range []string{"delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
		for _, key := range []string{"path", "fields", "source", "pagination", "sitemap_url", "url_template", "rescrape_policy", "strict_path", "request_headers", "expected_page_title", "url_allowlist", "job_filter", "source_identity", "include_item_values", "url_transform", "browser_expression", "slug_fields", "total", "render", "timeout", "enrich", "require_item_values", "expected_hiring_organization", "wait", "stealth", "base_salary", "board_gone_statuses", "proxy", "skip_ssl", "ssl_verify", "actions"} {
			allowed[key] = true
		}
	case "jobylon":
		allowed["company_id"], allowed["company_group_id"] = true, true
	case "phenom":
		for _, key := range []string{"sitemap_url", "keep_languages", "url_exclude", "proxy", "render", "skip_ssl", "ssl_verify", "path", "source", "pagination", "slug_fields", "url_template", "rescrape_policy", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "jazzhr", "gupy":
		allowed["tenant"] = true
	case "breezy":
		allowed["slug"], allowed["portal_url"] = true, true
		for _, key := range []string{"delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "gem":
		allowed["slug"] = true // Retained legacy alias; Python selects token or URL.
	case "ashby":
		allowed["org"] = true // Legacy aliases are retained, never selected as tokens.
		allowed["blast_radius_floor"] = true
	case "lever":
		allowed["company"] = true
		allowed["region"] = true
		allowed["exclude_blank_posting_ids"] = true
	case "recruitee":
		allowed["slug"], allowed["api_base"], allowed["url_filter"] = true, true, true
		allowed["company"], allowed["company_slug"] = true, true
	case "pinpoint":
		allowed["slug"] = true
	case "personio":
		allowed["slug"], allowed["language"], allowed["backfill_languages"] = true, true, true
	case "rss":
		allowed["location_country_fallbacks"] = true
		allowed["warmup_url"] = true
		allowed["rescrape_policy"] = true
		allowed["resolve_job_invite_identity"] = true
		allowed["preset"], allowed["feed_url"] = true, true
		allowed["identity_migration"] = true
		// A retained receipt without an active migration marker is inert in
		// the original processor. Bind it without enabling identity retirement.
		allowed["_identity_migration_receipt"] = true
		allowed["variant"], allowed["agency"], allowed["tenant"], allowed["customer"] = true, true, true, true
		var legacyMetadata map[string]json.RawMessage
		if json.Unmarshal([]byte(config["metadata"]), &legacyMetadata) == nil {
			if string(legacyMetadata["variant"]) == `"legacy"` {
				allowed["host"], allowed["listing_url"], allowed["jobs"] = true, true, true
			}
			if string(legacyMetadata["preset"]) == `"successfactors"` && string(legacyMetadata["variant"]) == `"rmk"` {
				allowed["brand"], allowed["locale"] = true, true
			}
		}
		for _, key := range []string{"url", "url_filter", "url_allowlist", "url_transform", "job_filter", "description_mode", "fetch_company", "detail_fields", "company", "pagination", "render", "wait", "wait_fallback", "timeout", "browser_backend", "routing_revision", "proxy"} {
			allowed[key] = true
		}
	case "workday":
		allowed["url_filter"], allowed["url_transform"] = true, true
		for _, key := range []string{"company", "wd_instance", "site", "all_sites", "sites", "search_text", "split_facet", "facet_union", "tenant", "board", "board_id", "employer", "site_id", "instance", "job_board", "board_slug", "ssl_verify", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "smartrecruiters":
		for _, key := range []string{"company", "company_identifier", "canonical_identity", "canonical_job_id_url_template", "language_preference", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "join":
		for _, key := range []string{"slug", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "dom":
		allowed["oracle_adf_job_ids"] = true
		// Legacy DOM metadata keeps these aliases but Python never reads them.
		// Retain them in the full ownership hash without selecting another URL
		// or applying an additional link filter.
		allowed["url"], allowed["job_link_pattern"] = true, true
		allowed["my_job_shop"], allowed["tupu360_listing"] = true, true
		allowed["title_matched_url_scan"] = true
		allowed["require_pdf_text"], allowed["require_unexpired_pdf"] = true, true
		allowed["fingerprint_response"] = true
		allowed["fetch_url_transform"] = true
		for _, key := range dom.ListingProviderKeys {
			allowed[key] = true
		}
		for _, key := range []string{"bot_protection", "inactive_detail_states", "exclude_detail_selector", "include_board_url", "require_jsonld_jobposting", "advertised_total", "empty_states", "empty_selector", "empty_text", "rich_rows", "onclick_selector", "script_json_links", "url_filter", "url_allowlist", "url_transform", "job_filter", "link_selector", "render", "proxy", "skip_ssl", "ssl_verify", "actions", "pagination", "transport_attempts", "request_headers", "retry_statuses", "encoding", "wait", "timeout", "headless", "channel", "stealth", "persistent_context", "user_agent", "wait_fallback", "resource_policy", "browser_backend", "routing_revision", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}

	case "icims":
		for _, key := range []string{"host", "job_hosts", "dedupe_job_ids_from_hosts", "cross_locale_dedupe", "jibe_url", "jibe_job_hosts", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "sitemap":
		for _, key := range []string{"sitemap_url", "xml_attempts", "url_filter", "url_transform", "url", "urls", "proxy", "render", "skip_ssl", "ssl_verify", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "workable":
		allowed["proxy"] = true
		for _, key := range []string{"delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "oracle_hcm":
		for _, key := range oracle.ConfigKeys {
			allowed[key] = true
		}
		for _, key := range []string{"sitemap_url", "proxy", "url_filter", "url_allowlist", "url_transform", "delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	case "api_sniffer":
		allowed["warmup_url"] = true
		allowed["api_url_match"] = true
		allowed["require_pdf_pattern"], allowed["require_unexpired_pdf"] = true, true
		allowed["url_transform"] = true
		for _, key := range apisniffer.ConfigKeys {
			allowed[key] = true
		}
		for _, key := range []string{"delist_threshold", "drop_threshold", "blast_radius_floor"} {
			allowed[key] = true
		}
	default:
		return nil, ErrUnsupportedProfile
	}
	if sharedServiceAnnotationProvider(config["crawler_type"]) {
		allowed["defaults"], allowed["rescrape_policy"] = true, true
	}
	md, err := profileMetadataFields(config["metadata"], allowed)
	// SQL sync preserves discovered sitemap metadata when these providers
	// replace a sitemap monitor. Keep it in the immutable configuration hash;
	// their request builders continue to use only the selected API/listing.
	if err == nil && (config["crawler_type"] == "talentbrew" || config["crawler_type"] == "oracle_hcm") {
		if raw, present := md["sitemap_url"]; present && string(raw) != "null" {
			var retained string
			if json.Unmarshal(raw, &retained) != nil {
				return nil, ErrUnsupportedProfile
			}
		}
	}
	if err == nil && (sharedServiceAnnotationProvider(config["crawler_type"]) || config["crawler_type"] == "rss") {
		err = validateSharedServiceAnnotations(md)
	}
	return md, err
}

// InspectRichMonitor admits only the existing complete API/skip contracts.
// It reuses the Greenhouse authority/interval/transport validation, then binds
// the original provider configuration. It never fetches the configured URL.
func InspectRichMonitor(boardID string, config map[string]string) (GreenhouseMonitorProfile, error) {
	if config["crawler_type"] == "greenhouse" {
		return InspectGreenhouseMonitor(boardID, config)
	}
	md, err := richProfileMetadata(config)
	if err != nil {
		return GreenhouseMonitorProfile{}, err
	}
	if SecondaryProvider(config["crawler_type"]) {
		return inspectSecondaryMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "mokahr" || config["crawler_type"] == "almacareer" || config["crawler_type"] == "eightfold" {
		return inspectProviderBatchMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "inline" {
		return inspectInlineMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "beisen" {
		return inspectBeisenMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "nextdata" {
		return inspectNextdataMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "jobylon" {
		return inspectJobylonMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "phenom" {
		return inspectPhenomMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "gupy" {
		return inspectGupyMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "jazzhr" {
		return inspectJazzHRMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "breezy" {
		return inspectBreezyMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "personio" {
		return inspectPersonioRich(boardID, config, md)
	}
	if config["crawler_type"] == "rss" {
		return inspectRSSRich(boardID, config, md)
	}
	if config["crawler_type"] == "workday" {
		return inspectWorkdayMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "api_sniffer" {
		return inspectAPISnifferMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "icims" {
		return inspectICIMSMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "oracle_hcm" {
		return inspectOracleMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "join" {
		return inspectJoinMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "dom" {
		return inspectDOMMonitor(boardID, config, md)
	}

	if config["crawler_type"] == "sitemap" {
		return inspectSitemapMonitor(boardID, config, md)
	}
	if config["crawler_type"] == "smartrecruiters" || config["crawler_type"] == "workable" {
		return inspectAPIMonitor(boardID, config, md)
	}
	var token, region string
	var tenantEndpoint string
	if config["crawler_type"] == "recruitee" || config["crawler_type"] == "pinpoint" {
		tenantEndpoint, err = richTenantEndpoint(config, md)
		if err != nil {
			return GreenhouseMonitorProfile{}, err
		}
	}
	if config["crawler_type"] == "recruitee" {
		// A rejected filter must fail before registry publication. The worker
		// applies this same bounded URL policy before inventory normalization.
		if _, err := FeedMonitorURLRules(config); err != nil {
			return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
		}
	}
	if tenantEndpoint != "" {
		// These providers select slug/api_base, not the legacy token aliases.
		token = "provider-token"
	} else {
		if raw, exists := md["token"]; exists && json.Unmarshal(raw, &token) != nil {
			return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
		}
		if token == "" {
			pattern := ashbyURLToken
			if config["crawler_type"] == "gem" {
				pattern = gemURLToken
			}
			if config["crawler_type"] == "lever" {
				pattern = leverURLToken
			}
			if match := pattern.FindStringSubmatch(config["board_url"]); match != nil {
				token = match[1]
				ignored := map[string]bool{"api": true, "js": true, "css": true, "assets": true, "posting-api": config["crawler_type"] == "ashby", "v0": config["crawler_type"] == "lever"}
				if ignored[token] {
					token = ""
				}
			}
		}
	}
	if !richProviderToken.MatchString(token) || token == "." || token == ".." {
		return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
	}
	if config["crawler_type"] == "gem" && (!regexp.MustCompile(`^[\pL\pN_-]+$`).MatchString(token) || map[string]bool{"api": true, "www": true, "app": true, "docs": true, "help": true, "support": true}[token]) {
		return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
	}
	if config["crawler_type"] == "lever" {
		if raw, exists := md["region"]; exists && json.Unmarshal(raw, &region) != nil {
			return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
		}
		if region == "" && leverEURegion.MatchString(config["board_url"]) {
			region = "eu"
		}
	}
	leverExcludedBlankIDs := ""
	if config["crawler_type"] == "lever" {
		leverExcludedBlankIDs, err = leverBlankPostingExclusions(md["exclude_blank_posting_ids"])
		if err != nil {
			return GreenhouseMonitorProfile{}, err
		}
	}
	// Admission retains the original values for binding. Only the validation
	// copy supplies a canonical token and drops provider-specific aliases.
	independentJSONLDDetail := false
	if config["crawler_type"] == "ashby" || config["crawler_type"] == "lever" || config["crawler_type"] == "recruitee" {
		var scraper string
		if json.Unmarshal(md["scraper_type"], &scraper) == nil && scraper == "json-ld" {
			allowed := map[string]bool{}
			if config["crawler_type"] == "ashby" {
				allowed["base_salary"] = true
			}
			_, err := monitorEnrichmentFields(config, allowed)
			if err != nil {
				return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
			}
			independentJSONLDDetail = true
		}
	}
	// Explicit Lever enrichment schedules the independent detail assignment.
	// Keep list requests sealed to the existing Lever API and bind all original
	// scraper options rather than passing them through the skip validator.
	leverEnrichment := false
	if config["crawler_type"] == "lever" {
		var scraper string
		if json.Unmarshal(md["scraper_type"], &scraper) == nil && scraper == "api_sniffer" {
			fields, err := leverMonitorEnrichment(config)
			if err != nil || len(fields) == 0 {
				return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
			}
			leverEnrichment = true
		}
	}
	validation := cloneConfig(config)
	validation["crawler_type"] = "greenhouse"
	validationMD := make(map[string]json.RawMessage)
	for key, value := range md {
		if greenhouseMetadataFields[key] {
			validationMD[key] = value
		}
	}
	if independentJSONLDDetail || leverEnrichment {
		// Detail assignments are independently validated and executed. Keep
		// the complete original options in the immutable binding below.
		validationMD["scraper_type"] = json.RawMessage(`"skip"`)
		validationMD["scraper_config"] = json.RawMessage("null")
		validation["scraper_needs_browser"] = "0"
	}
	if tenantEndpoint != "" {
		// Python skip monitors ignore leftover detail options unless an
		// explicit nonempty enrich list delegates fields to detail scraping.
		// Keep the original options in the binding while validating that no
		// detail work is required (for example Ergon's retained DOM steps).
		if raw, exists := md["scraper_config"]; exists {
			var options map[string]json.RawMessage
			if json.Unmarshal(raw, &options) != nil {
				return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
			}
			if raw, exists := options["enrich"]; exists {
				var fields []json.RawMessage
				if json.Unmarshal(raw, &fields) != nil || len(fields) != 0 {
					return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
				}
			}
			validationMD["scraper_config"] = json.RawMessage("null")
		}
	}
	// The common validator checks authority and transport policy. Provider
	// tokens have their own path-component contract, including dots and spaces.
	validationMD["token"], _ = json.Marshal("provider-token")
	body, err := json.Marshal(validationMD)
	if err != nil {
		return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
	}
	validation["metadata"] = string(body)
	profile, err := InspectGreenhouseMonitor(boardID, validation)
	if err != nil {
		return GreenhouseMonitorProfile{}, err
	}
	if raw, exists := md["blast_radius_floor"]; exists && strings.TrimSpace(string(raw)) != "null" {
		var floor float64
		if json.Unmarshal(raw, &floor) != nil || floor < 0 || floor > 1 {
			return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
		}
	}
	stable, err := stableGreenhouseConfig(config, md)
	if independentJSONLDDetail || leverEnrichment {
		stable, err = stableJSONLDConfig(config, md)
	}
	if err != nil {
		return GreenhouseMonitorProfile{}, err
	}
	body, err = json.Marshal(struct {
		BoardID string            `json:"board_id"`
		Config  map[string]string `json:"config"`
	}{boardID, stable})
	if err != nil {
		return GreenhouseMonitorProfile{}, ErrUnsupportedProfile
	}
	digest := sha256.Sum256(body)
	profile.EffectiveConfigSHA256 = hex.EncodeToString(digest[:])
	profile.SnapshotSHA256 = configDigest(config)
	profile.Provider, profile.Region = config["crawler_type"], region
	profile.Token = token
	profile.LeverExcludeBlankPostingIDs = leverExcludedBlankIDs
	profile.Profile = profile.Provider + ".token-skip/v1"
	switch profile.Provider {
	case "gem":
		profile.Endpoint = "https://api.gem.com/job_board/v0/" + url.PathEscape(token) + "/job_posts/"
	case "ashby":
		profile.Endpoint = "https://api.ashbyhq.com/posting-api/job-board/" + url.PathEscape(token) + "?includeCompensation=true"
	case "lever":
		host := "api.lever.co"
		if region == "eu" {
			host = "api.eu.lever.co"
		}
		profile.Endpoint = "https://" + host + "/v0/postings/" + url.PathEscape(token) + "?limit=100&skip=0"
	case "recruitee":
		profile.Endpoint, profile.Profile = tenantEndpoint, "recruitee.api-skip/v1"
	case "pinpoint":
		profile.Endpoint, profile.Profile = tenantEndpoint, "pinpoint.slug-skip/v1"
	}
	if independentJSONLDDetail || leverEnrichment {
		profile.Profile = strings.Replace(profile.Profile, "-skip/v1", "-items/v1", 1)
	}
	return profile, nil
}

// Lever's selected description/date scraper remains independently scheduled;
// the listing owns all other fields and provides a fallback for new rows.
func leverMonitorEnrichment(config map[string]string) ([]string, error) {
	return monitorEnrichmentFields(config, map[string]bool{"description": true, "date_posted": true})
}

func ashbyMonitorEnrichment(config map[string]string) ([]string, error) {
	return monitorEnrichmentFields(config, map[string]bool{"base_salary": true})
}
