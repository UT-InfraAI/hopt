package ui

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/charmbracelet/lipgloss"
	"github.com/muesli/termenv"

	"github.com/UT-InfraAI/hopt/cli/internal/backend"
)

func feed(t *testing.T, m Progress, events ...string) Progress {
	t.Helper()
	for _, raw := range events {
		var ev backend.Event
		if err := json.Unmarshal([]byte(raw), &ev); err != nil {
			t.Fatal(err)
		}
		next, _ := m.Update(evMsg(ev))
		m = next.(Progress)
	}
	return m
}

func midRun(t *testing.T) Progress {
	m := Progress{start: time.Now().Add(-17*time.Minute - 42*time.Second), width: 96, frame: 40}
	m = feed(t, m,
		`{"type":"harness","harness":"earendil-works__pi","repo":"earendil-works/pi","stars":121282,"language":"TypeScript","commit":"3f2a91c0d","steps":["fetch","single","single+deep","triage","verify","repro","measure"]}`,
		`{"type":"stage","stage":"fetch","status":"running"}`,
		`{"type":"stage","stage":"fetch","status":"done","detail":{"commit":"3f2a91c0d"}}`,
		`{"type":"stage","stage":"single","status":"running"}`,
		`{"type":"stage","stage":"single","status":"done","detail":{"candidates":3,"unverified":0}}`,
		`{"type":"stage","stage":"single+deep","status":"running"}`,
		`{"type":"stage","stage":"single+deep","status":"done","detail":{"candidates":5,"unverified":0}}`,
		`{"type":"stage","stage":"triage","status":"running"}`,
		`{"type":"stage","stage":"triage","status":"done","detail":{"candidates":5,"upstream_hits":23}}`,
		`{"type":"stage","stage":"verify","status":"running"}`,
		`{"type":"progress","stage":"verify","done":3,"total":5,"item":"Compaction summarizer is a forced-cold request; a warm variant could reuse the prefix"}`,
	)
	for _, r := range m.rows {
		if !r.started.IsZero() {
			r.started = r.started.Add(-4 * time.Minute)
		}
	}
	return m
}

const piSummary = `{"type":"summary","harness":"earendil-works__pi","repo":"earendil-works/pi","stars":121282,"out":"runs/pi-20261111/earendil-works__pi","errors":{},"outcomes":[
 {"id":"a","title":"Anthropic API: a single moving tail marker misses the ~20-block lookback after large block runs","status":"confirmed","upstream":"new","weighted_delta":9806.2,"model":"anthropic/claude-haiku-5.5",
  "totals":{"bug":{"input":6,"write":42702,"read":10974,"output":32},"fixed":{"input":6,"write":34174,"read":19512,"output":32}}},
 {"id":"b","title":"Bedrock: a tail-only cachePoint cannot reach the previous write after a wide tool turn","status":"reproduced","upstream":"new","reproduced":"yes","measure_note":"no comparable request pair"},
 {"id":"c","title":"Split-turn compaction makes two summarization requests one after the other","status":"rejected","intended":"yes","reachable":"yes","upstream_ref":"#5536"},
 {"id":"d","title":"Compaction summarizer is a forced-cold request","status":"rejected","intended":"yes","reachable":"yes"},
 {"id":"e","title":"Inline MoA reruns every advisor on each tool iteration","status":"rejected","reachable":"no"},
 {"id":"f","title":"Move semantic recall after stable history","status":"confirmed","value":"conditional","breakeven":5,"weighted_delta":3000,"model":"m","totals":{"bug":{"input":10,"write":100,"read":10},"fixed":{"input":1,"write":50,"read":90}}},
 {"id":"g","title":"Sliding count window","status":"rejected","reason":"measured net loss","intended":"yes"}]}`

func TestProgressAndSummaryRender(t *testing.T) {
	lipgloss.SetColorProfile(termenv.TrueColor)
	m := midRun(t)
	view := m.View()
	for _, want := range []string{"HOpt", "earendil-works/pi", "scan", "trace", "verify", "3/5", "funnel", "5 traced"} {
		if !strings.Contains(stripANSI(view), want) {
			t.Fatalf("progress view lacks %q:\n%s", want, stripANSI(view))
		}
	}
	var ev backend.Event
	if err := json.Unmarshal([]byte(piSummary), &ev); err != nil {
		t.Fatal(err)
	}
	summary := Summary(96, ev, "runs/pi-20261111", 57*time.Minute+12*time.Second)
	for _, want := range []string{"PROVEN", "deliberate design #5536", "unreachable code", "not measurable",
		"pays off from request 5", "costs more than it saves"} {
		if !strings.Contains(stripANSI(summary), want) {
			t.Fatalf("summary lacks %q:\n%s", want, stripANSI(summary))
		}
	}
	if dir := os.Getenv("SNAPSHOT_DIR"); dir != "" {
		_ = os.WriteFile(filepath.Join(dir, "progress.ansi"), []byte(view), 0o644)
		_ = os.WriteFile(filepath.Join(dir, "summary.ansi"), []byte(Header(96, -1)+summary), 0o644)
		_ = os.WriteFile(filepath.Join(dir, "header-frames.ansi"),
			[]byte(Header(96, 6)+Header(96, 14)+Header(96, 30)), 0o644)
	}
}

func stripANSI(s string) string {
	var sb strings.Builder
	esc := false
	for _, r := range s {
		switch {
		case r == '\x1b':
			esc = true
		case esc && (r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z'):
			esc = false
		case !esc:
			sb.WriteRune(r)
		}
	}
	return sb.String()
}

func TestMixScalesBothArmsOnOneRuler(t *testing.T) {
	lipgloss.SetColorProfile(termenv.Ascii)
	full := stripANSI(Mix(10, 50, 50, 0, 100))
	half := stripANSI(Mix(10, 25, 25, 0, 100))
	if strings.Count(full, "▮") != 10 || strings.Count(half, "▮") != 5 {
		t.Fatalf("mix cells: %q %q", full, half)
	}
}

func TestWhyNamesAnInconclusiveAnswerCheck(t *testing.T) {
	o := backend.Outcome{Status: "reproduced", MeasureNote: "answer check inconclusive: baseline itself varies: x"}
	if got := why(o); got != "saves cost; answers vary even unchanged" {
		t.Fatalf("why = %q", got)
	}
	o.MeasureNote = "no comparable request pair"
	if got := why(o); got != "not measurable on the live API" {
		t.Fatalf("why = %q", got)
	}
}

func TestWhyMarksResultsMeasuredOutsideThePipeline(t *testing.T) {
	o := backend.Outcome{Status: "confirmed", Source: "standalone"}
	if got := why(o); got != "measured in a standalone replay" {
		t.Fatalf("why = %q", got)
	}
}
