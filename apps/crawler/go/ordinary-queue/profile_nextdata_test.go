package queue

import (
	"encoding/json"
	apisniffer "github.com/colophon-group/jobseek/apps/crawler/go/api-sniffer-monitor"
	"testing"
)

func TestNextdataKnownBrowserDocumentTransformBindsExactExpression(t *testing.T) {
	c := profileConfig()
	c["crawler_type"], c["monitor_needs_browser"] = "nextdata", "1"
	md := map[string]any{"source": "browser", "browser_expression": apisniffer.FloridaCourtsBrowserExpression, "path": "items", "url_template": "{url}", "fields": map[string]string{"title": "title"}}
	encode := func() { b, _ := json.Marshal(md); c["metadata"] = string(b) }
	encode()
	p, err := InspectRichMonitor(profileBoardID, c)
	if err != nil || p.Profile != "nextdata.rendered-items/v1" || MonitorWorker(p) != Browser {
		t.Fatal(err)
	}
	o, nav, err := RenderedNextdataMonitorOptions(c)
	if err != nil || o.BrowserDocumentTransform != "florida-courts" || !o.Strict || nav["render"] != true {
		t.Fatal("browser transform lost failure/render contract", err)
	}
	md["browser_expression"] = apisniffer.FloridaCourtsBrowserExpression + "; other()"
	encode()
	if _, err := InspectRichMonitor(profileBoardID, c); err == nil {
		t.Fatal("changed expression gained authority")
	}
	md["browser_expression"] = apisniffer.FloridaCourtsBrowserExpression
	md["stealth"] = true
	encode()
	if _, err := InspectRichMonitor(profileBoardID, c); err == nil {
		t.Fatal("unproved stealth gained authority")
	}
	delete(md, "stealth")
	encode()
	c["monitor_needs_browser"] = "0"
	if _, err := InspectRichMonitor(profileBoardID, c); err == nil {
		t.Fatal("simple worker adopted browser expression")
	}
}

func TestRenderedNextdataProfilesBindNavigationAndSeparateBrowserOwner(t *testing.T) {
	for _, fields := range []string{``, `,"fields":{"title":"title"}`} {
		c := profileConfig()
		c["crawler_type"], c["monitor_needs_browser"] = "nextdata", "1"
		c["metadata"] = `{"render":true,"wait":"domcontentloaded","timeout":120000,"path":"jobs","url_template":"https://example.com/jobs/{id}"` + fields + `}`
		p, err := InspectRichMonitor(profileBoardID, c)
		if err != nil || MonitorWorker(p) != Browser || monitorWorkerProfile(c) != Browser {
			t.Fatal("rendered inventory lost browser binding", err)
		}
		want := "nextdata.rendered-urls/v1"
		if fields != "" {
			want = "nextdata.rendered-items/v1"
		}
		if p.Profile != want {
			t.Fatal(p.Profile)
		}
		o, nav, err := RenderedNextdataMonitorOptions(c)
		if err != nil || o.BoardURL != c["board_url"] || nav["timeout"] != float64(120000) {
			t.Fatal("navigation controls lost", err)
		}
		c["metadata"] = `{"render":true,"wait":"load","timeout":120000,"path":"jobs","url_template":"https://example.com/jobs/{id}"` + fields + `}`
		other, err := InspectRichMonitor(profileBoardID, c)
		if err != nil || other.EffectiveConfigSHA256 == p.EffectiveConfigSHA256 {
			t.Fatal("navigation change retained binding", err)
		}
		c["monitor_needs_browser"] = "0"
		if _, err := InspectRichMonitor(profileBoardID, c); err == nil {
			t.Fatal("simple owner adopted rendered inventory")
		}
	}
}

func TestNextdataProfilesBindSemanticConfigurationAndPaginationWitness(t *testing.T) {
	c := profileConfig()
	c["crawler_type"] = "nextdata"
	c["metadata"] = `{"path":"jobs","url_template":"https://example.com/jobs/{id}","pagination":{"path":"pagination","page_count":"pages","page_param":"page"},"scraper_type":"json-ld"}`
	p, err := InspectRichMonitor(profileBoardID, c)
	if err != nil || p.Profile != "nextdata.embedded-urls/v1" {
		t.Fatal("URL inventory unavailable", err)
	}
	c["metadata"] = `{"scraper_type":"json-ld","pagination":{"page_param":"page","page_count":"pages","path":"pagination"},"url_template":"https://example.com/jobs/{id}","path":"jobs"}`
	other, err := InspectRichMonitor(profileBoardID, c)
	if err != nil || other.EffectiveConfigSHA256 != p.EffectiveConfigSHA256 {
		t.Fatal("semantic metadata changed binding", err)
	}
	o, err := NextdataMonitorOptions(c)
	if err != nil {
		t.Fatal(err)
	}
	page, err := o.PageURL(1)
	if err != nil {
		t.Fatal(err)
	}
	if !NextdataMonitorResourceMatches(p, c, page) || NextdataMonitorResourceMatches(p, c, "https://other.example/jobs?page=2") || NextdataMonitorResourceMatches(p, c, c["board_url"]+"?page=2&unbound=1") {
		t.Fatal("response page escaped configured authority")
	}
	c["metadata"] = `{"path":"jobs","url_template":"https://example.com/jobs/{id}","fields":{"title":"name"},"scraper_type":"json-ld","scraper_config":{"enrich":["description"]}}`
	rich, err := InspectRichMonitor(profileBoardID, c)
	if err != nil || rich.Profile != "nextdata.embedded-items/v1" || rich.EffectiveConfigSHA256 == p.EffectiveConfigSHA256 {
		t.Fatal("rich configuration did not bind fields", err)
	}
}

func TestNextdataRefusesUnfinishedAuthorityAndInvalidOptions(t *testing.T) {
	for _, extra := range []string{`"render":true`, `"source":"browser"`, `"source_identity":{"provider":"heyjobs","tenant":"fixture","field":"id"}`, `"board_gone_statuses":[404]`, `"expected_hiring_organization":"Fixture"`, `"strict_path":"false"`, `"fields":{"title":{"unknown":"name"}}`, `"pagination":{"path":"pagination","page_count":"pages","concurrency":6}`, `"unknown":true`} {
		c := profileConfig()
		c["crawler_type"], c["metadata"] = "nextdata", `{"path":"jobs","url_template":"https://example.com/jobs/{id}",`+extra+`}`
		if _, err := InspectRichMonitor(profileBoardID, c); err == nil {
			t.Fatalf("unproved option acquired owner: %s", extra)
		}
	}
}

func TestItemListBrowserProjectionBindsStrictHeldDocument(t *testing.T) {
	c := profileConfig()
	c["crawler_type"], c["monitor_needs_browser"] = "nextdata", "1"
	md := map[string]any{"source": "browser", "browser_expression": apisniffer.ItemListBrowserExpression, "path": "jobs", "url_template": "{url}", "render": true, "scraper_type": "dom"}
	body, _ := json.Marshal(md)
	c["metadata"] = string(body)
	p, err := InspectRichMonitor(profileBoardID, c)
	o, _, e := RenderedNextdataMonitorOptions(c)
	if err != nil || e != nil || p.Profile != "nextdata.rendered-urls/v1" || !o.Strict || o.BrowserDocumentTransform != "itemlist-talent-pool" {
		t.Fatal("strict source projection not admitted", err, e)
	}
	md["browser_expression"] = apisniffer.ItemListBrowserExpression + "; other()"
	body, _ = json.Marshal(md)
	c["metadata"] = string(body)
	if _, err := InspectRichMonitor(profileBoardID, c); err == nil {
		t.Fatal("unqualified expression admitted")
	}
}

func TestNextdataTitleFilterRequiresCompleteStaticInventoryWithTitles(t *testing.T) {
	const base = `{"path":"jobs","url_template":"https://example.com/jobs/{id}","fields":{"title":"title"}`
	const filter = `,"job_filter":{"field":"title","exclude":"(?i)banco de talentos"}`
	config := profileConfig()
	config["crawler_type"] = "nextdata"
	config["metadata"] = base + filter + "}"
	profile, err := InspectRichMonitor(profileBoardID, config)
	if err != nil || profile.Profile != "nextdata.embedded-items/v1" {
		t.Fatalf("static rich inventory rejected a title filter: %v", err)
	}
	for _, metadata := range []string{
		`{"path":"jobs","url_template":"https://example.com/jobs/{id}"` + filter + "}",
		base + `,"job_filter":{"field":"description","exclude":"training"}}`,
		base + `,"job_filter":{"field":"title","exclude":"("}}`,
		base + filter + `,"pagination":{"path":"pagination","page_count":"pages"}}`,
	} {
		config["metadata"] = metadata
		if _, err := InspectRichMonitor(profileBoardID, config); err == nil {
			t.Errorf("unsupported title filtering config admitted: %s", metadata)
		}
	}
	config["monitor_needs_browser"] = "1"
	config["metadata"] = base + filter + `,"render":true}`
	if _, err := InspectRichMonitor(profileBoardID, config); err == nil {
		t.Fatal("unqualified rendered title filter admitted")
	}
}
