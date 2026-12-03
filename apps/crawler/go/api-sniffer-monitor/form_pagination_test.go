package apisniffer

import (
	"encoding/json"
	"net/url"
	"testing"
)

func TestURLFormJSONPaginationPreservesOtherFields(t *testing.T) {
	body := "tenant=15955&filterCri=" + url.QueryEscape(`{"paginationStartNo":0,"sort":{"ascending":false},"search":"caf\u00e9 \\d+"}`) + "&region=in"
	updated, err := setBodyParam(body, "filterCri.paginationStartNo", 20)
	if err != nil {
		t.Fatal(err)
	}
	values, err := url.ParseQuery(updated)
	if err != nil || values.Get("tenant") != "15955" || values.Get("region") != "in" {
		t.Fatal("pagination changed other form fields")
	}
	var filters struct {
		PaginationStartNo int
		Sort              map[string]bool
		Search            string
	}
	if err := json.Unmarshal([]byte(values.Get("filterCri")), &filters); err != nil {
		t.Fatal("pagination output is not valid JSON")
	}
	ascending, hasSort := filters.Sort["ascending"]
	if filters.PaginationStartNo != 20 || !hasSort || ascending || filters.Search != `café \d+` {
		t.Fatal("pagination lost nested JSON values")
	}
}

func TestURLFormPaginationLiteralDottedFieldTakesPrecedence(t *testing.T) {
	const original = "filterCri=not-json&filterCri.paginationStartNo=0"
	actual, err := setBodyParam(original, "filterCri.paginationStartNo", 20)
	if err != nil || actual != "filterCri=not-json&filterCri.paginationStartNo=20" {
		t.Fatal("literal form field no longer takes precedence", err)
	}
	if _, err := setBodyParam("filterCri=not-json", "filterCri.paginationStartNo", 20); err == nil {
		t.Fatal("pagination accepted malformed nested JSON")
	}
}
