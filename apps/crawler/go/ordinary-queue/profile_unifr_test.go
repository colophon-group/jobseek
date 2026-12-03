package queue

import (
	"encoding/csv"
	"encoding/json"
	"os"
	"testing"
)

const unifrLawBoardSlug = "university-of-fribourg-law"
const unifrLawBoardURL = "https://www.unifr.ch/ius/de/fakultaet/stellen.html"
const unifrLawCanonicalPDF = "https://www.unifr.ch/ius/de/assets/public/documents/offres-emploi/example.pdf"

func TestUnifrCurrentRegistryFixedSourceBindings(t *testing.T) {
	f, err := os.Open("../../data/boards.csv")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	rows, err := csv.NewReader(f).ReadAll()
	if err != nil {
		t.Fatal(err)
	}
	h := map[string]int{}
	for i, key := range rows[0] {
		h[key] = i
	}
	expectedSources := map[string]string{
		"university-of-fribourg-ami":                     "ami",
		"university-of-fribourg-biology":                 "biology",
		"university-of-fribourg-careers":                 "central",
		"university-of-fribourg-chemistry":               "chemistry",
		"university-of-fribourg-geo":                     "geosciences",
		"university-of-fribourg-physics":                 "physics",
		"university-of-fribourg-regional-school-service": "regional-school-service",
		"university-of-fribourg-ses":                     "ses",
	}
	seenSources := map[string]bool{}
	lawSeen := false
	for _, row := range rows[1:] {
		slug, monitor, boardURL := row[h["board_slug"]], row[h["monitor_type"]], row[h["board_url"]]
		source, named := expectedSources[slug]
		isLaw := slug == unifrLawBoardSlug || boardURL == unifrLawBoardURL
		if !isLaw && !named && monitor != "unifr" {
			continue
		}
		md := map[string]any{}
		if err := json.Unmarshal([]byte(row[h["monitor_config"]]), &md); err != nil || md == nil {
			t.Fatal("invalid monitor config for", slug)
		}
		md["scraper_type"] = row[h["scraper_type"]]
		if raw := row[h["scraper_config"]]; raw != "" {
			var scraper any
			if json.Unmarshal([]byte(raw), &scraper) != nil {
				t.Fatal("detail config")
			}
			md["scraper_config"] = scraper
		}
		body, _ := json.Marshal(md)
		c := profileConfig()
		c["board_slug"], c["crawler_type"], c["board_url"], c["metadata"] = slug, monitor, boardURL, string(body)
		if isLaw {
			if lawSeen {
				t.Fatal("duplicate UniFR Law board")
			}
			if row[h["company_slug"]] != "university-of-fribourg" || slug != unifrLawBoardSlug || boardURL != unifrLawBoardURL {
				t.Fatalf("unexpected UniFR Law registry identity: %s, %s", slug, boardURL)
			}
			lawSeen = true
			switch monitor {
			case "unifr":
				if md["source"] != "law" {
					t.Fatalf("unexpected UniFR Law fixed source: %v", md["source"])
				}
				assertUnifrFixedSource(t, c, md)
				assertUnifrLawPDF(t, c, unifrLawCanonicalPDF)
			case "dom":
				assertUnifrLawDOMPDF(t, c)
			default:
				t.Fatalf("unexpected UniFR Law monitor: %s", monitor)
			}
			continue
		}
		if !named || seenSources[slug] || monitor != "unifr" || md["source"] != source {
			t.Fatalf("unexpected or duplicate UniFR binding for %s: %s, %v", slug, monitor, md["source"])
		}
		seenSources[slug] = true
		assertUnifrFixedSource(t, c, md)
	}
	if !lawSeen {
		t.Fatal("missing UniFR Law registry binding")
	}
	for slug := range expectedSources {
		if !seenSources[slug] {
			t.Errorf("missing UniFR fixed-source binding for %s", slug)
		}
	}
}

func assertUnifrFixedSource(t *testing.T, c map[string]string, md map[string]any) {
	t.Helper()
	p, err := InspectRichMonitor(profileBoardID, c)
	if err != nil || p.Profile != "unifr.authoritative-items/v1" || p.Endpoint != c["board_url"] || MonitorWorker(p) != Simple || !SecondaryMonitorResourceMatches(p, c, p.Endpoint) {
		t.Fatal(c["board_slug"], err, p)
	}
	if SecondaryMonitorResourceMatches(p, c, "https://other.example/jobs") || SecondaryMonitorGone(c, p.Endpoint, 404, false) || SecondaryMonitorGone(c, p.Endpoint, 410, false) {
		t.Fatal("missing or foreign source admitted")
	}
	for _, change := range []string{"proxy", "source", "browser"} {
		bad := map[string]string{}
		for k, v := range c {
			bad[k] = v
		}
		if change == "browser" {
			bad["monitor_needs_browser"] = "1"
		} else {
			copyMD := map[string]any{}
			for k, v := range md {
				copyMD[k] = v
			}
			if change == "proxy" {
				copyMD[change] = true
			} else {
				copyMD[change] = "other"
			}
			encoded, _ := json.Marshal(copyMD)
			bad["metadata"] = string(encoded)
		}
		if _, err := InspectRichMonitor(profileBoardID, bad); err == nil {
			t.Fatal("unproven configuration admitted", change)
		}
	}
}

func assertUnifrLawDOMPDF(t *testing.T, config map[string]string) {
	t.Helper()
	const legacyPDF = "https://www.unifr.ch/ius/de/fakultaet/assets/public/documents/offres-emploi/example.pdf"
	const sharedPDF = "https://www.unifr.ch/ius/assets/public/documents/offres-emploi/example.pdf"
	p, err := InspectRichMonitor(profileBoardID, config)
	if err != nil || p.Provider != "dom" || p.Profile != "dom.direct-urls/v1" || p.Endpoint != unifrLawBoardURL || MonitorWorker(p) != Simple || !DOMMonitorResourceMatches(p, config, unifrLawBoardURL) {
		t.Fatal("UniFR Law native DOM monitor binding", err, p)
	}
	if DOMMonitorResourceMatches(p, config, "https://other.example/jobs") {
		t.Fatal("UniFR Law accepted a foreign monitor resource")
	}
	rules, err := FeedMonitorURLRules(config)
	if err != nil {
		t.Fatal("UniFR Law PDF URL rules", err)
	}
	for source, want := range map[string]string{legacyPDF: unifrLawCanonicalPDF, unifrLawCanonicalPDF: unifrLawCanonicalPDF, sharedPDF: sharedPDF} {
		url, keep, err := rules.Apply(source)
		if err != nil || !keep || url != want {
			t.Fatalf("UniFR Law PDF URL %s: got %q, keep=%t, error=%v", source, url, keep, err)
		}
		assertUnifrLawPDF(t, config, want)
	}
	for _, source := range []string{
		"https://other.example/ius/de/assets/public/documents/offres-emploi/example.pdf",
		"https://www.unifr.ch/ius/de/assets/public/documents/offres-emploi/20261119_Unterassistenz-Handels-Wirtschaftsrecht.pdf",
	} {
		if _, keep, err := rules.Apply(source); err != nil || keep {
			t.Fatalf("unexpected UniFR Law PDF %s: keep=%t, error=%v", source, keep, err)
		}
	}
}

func assertUnifrLawPDF(t *testing.T, config map[string]string, source string) {
	t.Helper()
	detail, err := inspectDetail(profileBoardID, config, source, Simple)
	if err != nil || detail.Profile != pdfDetailProfile || detail.Endpoint != source || detail.SourceURL != source || detail.PDFConfig["require_title_pattern"] != true {
		t.Fatal("UniFR Law independent native PDF detail binding", err, detail)
	}
}
