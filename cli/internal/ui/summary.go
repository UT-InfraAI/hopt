package ui

import (
	"fmt"
	"regexp"
	"strings"
	"time"

	"github.com/charmbracelet/lipgloss"

	"github.com/UT-InfraAI/hopt/cli/internal/backend"
)

// stage describes how far a lead got, in words a reader can act on. Proven findings run hot because a
// proven finding is a measured cache miss: the hottest thing the tool can show you.
type stage struct {
	glyph, label, legend string
	style                lipgloss.Style
}

var stages = map[string]stage{
	"confirmed":  {"●", "PROVEN", "reproduced with a test and measured on a live model", Hot},
	"reproduced": {"◐", "REPRODUCED", "failing test written; no live measurement", Warm},
	"kept":       {"○", "PLAUSIBLE", "survived code review; not reproduced yet", Cold},
	"rejected":   {"✕", "RULED OUT", "dropped after review or measurement", Dim},
	"unverified": {"·", "UNCHECKED", "found, not reviewed", Faint},
}

// StatusOrder is the order sections appear in: strongest evidence first.
var StatusOrder = []string{"confirmed", "reproduced", "kept", "rejected", "unverified"}

func verdict(status string) (string, string, lipgloss.Style) {
	s, ok := stages[status]
	if !ok {
		s = stages["unverified"]
	}
	return s.glyph, s.label, s.style
}

var issueRef = regexp.MustCompile(`#\d+`)

// upstreamText says whether maintainers already know, in plain words.
func upstreamText(o backend.Outcome) string {
	ref := issueRef.FindString(o.UpstreamRef)
	switch o.Upstream {
	case "new":
		return "not reported upstream"
	case "known":
		return strings.TrimSpace("already reported " + ref)
	case "fixed":
		return strings.TrimSpace("fixed upstream " + ref)
	}
	return ""
}

// why is the one-tag reason a lead stopped where it did, or the condition under which it pays off.
func why(o backend.Outcome) string {
	ref := issueRef.FindString(o.UpstreamRef)
	switch {
	case o.Status == "rejected" && strings.HasPrefix(o.Reason, "changes answers"):
		return "saves cost but changes answers"
	case o.Status == "rejected" && o.Reason == "measured negligible":
		return "no measurable saving"
	case o.Status == "rejected" && o.Reason == "measured net loss":
		return "costs more than it saves"
	case o.Status == "rejected" && o.Reachable == "no":
		return "unreachable code"
	case o.Status == "rejected" && o.Intended == "yes":
		return strings.TrimSpace("deliberate design " + ref)
	case o.Status == "rejected" && o.Mechanism == "no":
		return "mechanism does not hold"
	case o.Status == "rejected":
		return "refuted"
	case o.Source == "standalone":
		return "measured in a standalone replay"
	case o.Value == "conditional" && o.Breakeven > 0:
		return fmt.Sprintf("pays off from request %d", o.Breakeven)
	case o.Value == "net_win" && o.Quality != nil && *o.Quality:
		return "same answers"
	case o.Status == "reproduced" && strings.HasPrefix(o.MeasureNote, "answer check inconclusive"):
		return "saves cost; answers vary even unchanged"
	case o.Status == "reproduced" && o.MeasureNote != "":
		return "not measurable on the live API"
	case o.Status == "kept" && o.Reproduced == "no":
		return "did not reproduce"
	}
	return ""
}

func kindText(kind string) string {
	if kind == "opportunity" {
		return "optimization"
	}
	return "bug"
}

func tokens(v float64) string {
	if v >= 1000 {
		return fmt.Sprintf("%.1fk", v/1000)
	}
	return fmt.Sprintf("%.0f", v)
}

// costBars draws the measured prompt cost before and after the fix on one ruler: shorter is cheaper.
func costBars(width int, before, after float64) string {
	if before <= 0 {
		return ""
	}
	barW := min(max(width/3, 16), 44)
	cells := func(v float64) int { return min(int(v/max(before, after)*float64(barW)+0.5), barW) }
	pct := 100 * (before - after) / before
	line := func(label string, v float64, style lipgloss.Style, tail string) string {
		n := cells(v)
		return "    " + Dim.Render(fmt.Sprintf("%-7s", label)) + style.Render(strings.Repeat("█", n)) +
			Faint.Render(strings.Repeat("░", barW-n)) + "  " + Body.Render(fmt.Sprintf("%7s", tokens(v))) + tail + "\n"
	}
	saving := Hot.Bold(true).Render(fmt.Sprintf("  −%.0f%%", pct))
	if pct < 0 {
		saving = Dim.Render(fmt.Sprintf("  +%.0f%%", -pct))
	}
	return line("before", before, Hot, Dim.Render(" cost units")) + line("after", after, Cold, saving)
}

// Card renders one lead: a plain headline, what kind of thing it is, the evidence, and its original title.
func Card(width int, o backend.Outcome, showRepo bool) string {
	var sb strings.Builder
	headline := o.Headline
	if headline == "" {
		headline = o.Title
	}
	right := ""
	if showRepo {
		right = Muted.Render(o.Repo)
		if o.Repo == "" {
			right = Muted.Render(o.HarnessName)
		}
	}
	titleStyle := Ink
	if o.Status == "rejected" || o.Status == "unverified" {
		titleStyle = Muted
	}
	sb.WriteString("    " + Spread(width-4, titleStyle.Render(Clip(headline, width-8-lipgloss.Width(right))), right) + "\n")
	var meta []string
	for _, m := range []string{kindText(o.Kind), upstreamText(o), why(o)} {
		if m != "" {
			meta = append(meta, m)
		}
	}
	tail := ""
	if showRepo && o.Stars > 0 {
		tail = Dim.Render(stars(o.Stars))
	}
	sb.WriteString("    " + Spread(width-4, Dim.Render(strings.Join(meta, " · ")), tail) + "\n")
	if o.Status == "confirmed" && o.Weighted != nil {
		sb.WriteString(costBars(width, o.Weighted["bug"], o.Weighted["fixed"]))
	}
	if o.Headline != "" && o.Headline != o.Title {
		sb.WriteString("    " + Dim.Render(Clip("› "+o.Title, width-6)) + "\n")
	}
	return sb.String()
}

// Outcomes groups leads into evidence sections, each opened by what its label means.
func Outcomes(width int, items []backend.Outcome, showRepo bool) string {
	var sb strings.Builder
	for _, status := range StatusOrder {
		var group []backend.Outcome
		for _, o := range items {
			if o.Status == status {
				group = append(group, o)
			}
		}
		if len(group) == 0 {
			continue
		}
		s := stages[status]
		sb.WriteString("\n  " + s.style.Render(s.glyph) + " " + s.style.Bold(true).Render(s.label) +
			Dim.Render(fmt.Sprintf("  %d · %s", len(group), s.legend)) + "\n")
		if status == "confirmed" {
			sb.WriteString("    " + Dim.Render("bars: prompt cost of one test scenario, input + 1.25×cache write + 0.1×cache read;"+
				" measurement padding excluded") + "\n")
		}
		sb.WriteString("\n")
		for _, o := range group {
			sb.WriteString(Card(width, o, showRepo) + "\n")
		}
	}
	return sb.String()
}

// Summary is the payoff screen after a scan.
func Summary(width int, ev backend.Event, runDir string, elapsed time.Duration) string {
	var sb strings.Builder
	counts := map[string]int{}
	for _, o := range ev.Outcomes {
		counts[o.Status]++
	}
	var tally []string
	for _, s := range StatusOrder {
		if counts[s] > 0 {
			_, label, style := verdict(s)
			tally = append(tally, style.Render(fmt.Sprintf("%d %s", counts[s], strings.ToLower(label))))
		}
	}
	name := ev.Repo
	if name == "" {
		name = ev.Harness
	}
	sb.WriteString("\n  " + Spread(width, Ink.Render(name)+"  "+Muted.Render(stars(ev.Stars)),
		strings.Join(tally, Faint.Render(" · "))) + "\n")
	sb.WriteString("  " + HeavyRule(width) + "\n\n")
	if len(ev.Outcomes) == 0 {
		sb.WriteString("  " + Muted.Render("No leads survived citation checks.") + "\n")
	}
	sb.WriteString(Outcomes(width, ev.Outcomes, false))
	for step, msg := range ev.Errors {
		sb.WriteString("\n  " + Hot.Render("✕ "+step) + Dim.Render("  "+Clip(fmt.Sprint(msg), width-len(step)-6)) + "\n")
	}
	sb.WriteString("\n  " + Rule(width) + "\n")
	if ev.Out != "" {
		sb.WriteString("  " + Spread(width, Thermal("→", false)+" "+Body.Render(ev.Out), Dim.Render("run folder")) + "\n")
	}
	if runDir != "" {
		id := runDir[strings.LastIndex(runDir, "/")+1:]
		sb.WriteString("  " + Spread(width, "  "+Muted.Render("hopt report "+id+" --open"), Dim.Render("report")) + "\n")
	}
	if elapsed > 0 {
		sb.WriteString("\n  " + Spread(width, Strip(6, 1, -1)+" "+Muted.Render("complete"),
			Ink.Render(clock(elapsed))+" "+Dim.Render("elapsed")) + "\n")
	}
	return sb.String()
}
