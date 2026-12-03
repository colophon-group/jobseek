package worker

import (
	"context"
	"io"
	"net/http"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestPaycorDetailPreservesRepeatedAddressAndCompensation(t *testing.T) {
	const body = `<table><tr><td id="gnewtonJobPosition">Position: Deck Coordinator</td></tr>
	<tr><td id="gnewtonJobLocationInfo">1265 W Cruises Blvd.</td></tr>
	<tr><td id="gnewtonJobLocationInfo">Miami, FL</td></tr>
	<tr><td id="gnewtonJobLocationInfo">Miami, FL</td></tr>
	<tr><td id="gnewtonJobPayRange"><b>Pay Range:</b> $16 per hour</td></tr></table>
	<div id="gnewtonJobDescriptionText"><p>Coordinate port activities.</p></div>`
	corpus := readFinalDetailCorpus(t)
	profile := finalDetailProfile("paycor", corpus.Sources["paycor"])
	client := &http.Client{Transport: workdayDetailRoundTrip(func(req *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"text/html"}},
			Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
	})}
	got, reserved, err := fetchFinalStaticDetail(context.Background(), client, profile,
		func(context.Context, time.Duration) error { return nil })
	if err != nil || reserved != nil {
		t.Fatal("detail fetch failed", err, reserved)
	}
	if !reflect.DeepEqual(got["locations"], []string{"1265 W Cruises Blvd., Miami, FL"}) {
		t.Fatal("address lines were lost, reordered, or repeated", got["locations"])
	}
	want := map[string]any{"currency": "USD", "min": float64(16), "max": nil, "unit": "hour"}
	if !reflect.DeepEqual(got["base_salary"], want) {
		t.Fatal("explicit hourly compensation was not normalized", got["base_salary"])
	}
}
