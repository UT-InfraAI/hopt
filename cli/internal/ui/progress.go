package ui

import (
	"fmt"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"

	"github.com/UT-InfraAI/hopt/cli/internal/backend"
)

// stageInfo names each pipeline step and says, in a few words, what it is doing to the candidates.
var stageInfo = map[string][2]string{
	"fetch":              {"fetch", "pin the commit"},
	"single":             {"scan", "read for cache defects"},
	"single+deep":        {"trace", "follow each lead to the wire"},
	"single-repeat":      {"repeat", "nine independent scans"},
	"single-repeat+deep": {"trace", "follow each lead to the wire"},
	"debate":             {"debate", "four gates and a skeptic"},
	"debate+deep":        {"trace", "follow each lead to the wire"},
	"triage":             {"triage", "search upstream issues"},
	"verify":             {"verify", "try to refute each lead"},
	"repro":              {"reproduce", "sandboxed failing test"},
	"measure":            {"measure", "live A/B on Haiku 5.5"},
}

const labelW = 10

type row struct {
	key, status    string
	cached         bool
	detail         map[string]any
	err            string
	started, ended time.Time
	done, total    int
	item           string
}

// Progress is the bubbletea model for one scan: a header, the stage spine, and the live funnel.
type Progress struct {
	run      *backend.Run
	harness  backend.Event
	rows     []*row
	frame    int
	start    time.Time
	width    int
	wait     *backend.Event
	runInfo  backend.Event
	Summary  *backend.Event
	Done     *backend.Event
	Canceled bool
	quitting bool
}

type evMsg backend.Event
type closedMsg struct{}
type tickMsg time.Time

func NewProgress(run *backend.Run) Progress {
	cols, _ := TermSize()
	return Progress{run: run, start: time.Now(), width: Fit(cols)}
}

func (m Progress) listen() tea.Cmd {
	return func() tea.Msg {
		ev, ok := <-m.run.Events
		if !ok {
			return closedMsg{}
		}
		return evMsg(ev)
	}
}

func tick() tea.Cmd {
	return tea.Tick(time.Second/12, func(t time.Time) tea.Msg { return tickMsg(t) })
}

func (m Progress) Init() tea.Cmd { return tea.Batch(m.listen(), tick()) }

func (m *Progress) find(key string) *row {
	for _, r := range m.rows {
		if r.key == key {
			return r
		}
	}
	r := &row{key: key, status: "pending"}
	m.rows = append(m.rows, r)
	return r
}

func (m Progress) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.width = Fit(msg.Width)
	case tea.KeyMsg:
		if msg.Type == tea.KeyCtrlC || msg.String() == "q" {
			if !m.Canceled {
				m.Canceled = true
				m.run.Interrupt()
			}
		}
	case tickMsg:
		m.frame++
		if m.quitting {
			return m, nil
		}
		return m, tick()
	case closedMsg:
		m.quitting = true
		return m, tea.Quit
	case evMsg:
		ev := backend.Event(msg)
		switch ev.Type {
		case "run":
			m.runInfo = ev
		case "harness":
			m.harness = ev
			m.rows = nil
			for _, s := range ev.Steps {
				m.find(s)
			}
		case "stage":
			r := m.find(ev.Stage)
			if ev.Status == "running" && r.started.IsZero() {
				r.started = time.Now()
			}
			if ev.Status != "running" && r.ended.IsZero() {
				r.ended = time.Now()
			}
			r.status, r.cached, r.err = ev.Status, ev.Cached, ev.Error
			if ev.Detail != nil {
				r.detail = ev.Detail
			}
			m.wait = nil
		case "progress":
			for _, r := range m.rows {
				if r.key == ev.Stage {
					r.done, r.total, r.item = ev.Done, ev.Total, ev.Item
				}
			}
		case "wait":
			e := ev
			m.wait = &e
		case "summary":
			e := ev
			m.Summary = &e
		case "done":
			e := ev
			m.Done = &e
		}
		return m, m.listen()
	}
	return m, nil
}

func clock(d time.Duration) string {
	d = d.Round(time.Second)
	if d >= time.Hour {
		return fmt.Sprintf("%d:%02d:%02d", int(d.Hours()), int(d.Minutes())%60, int(d.Seconds())%60)
	}
	return fmt.Sprintf("%d:%02d", int(d.Minutes()), int(d.Seconds())%60)
}

// Header is the wordmark line: name, the cache strip, the tagline.
func Header(width, frame int) string {
	word := Ink.Render("HOpt")
	strip := Strip(18, 2, frame)
	tag := Dim.Render("prompt-cache defect hunter")
	return "  " + Spread(width, word+"  "+strip, tag) + "\n  " + Rule(width) + "\n"
}

func stars(n float64) string {
	switch {
	case n >= 1000:
		return fmt.Sprintf("★ %.1fk", n/1000)
	case n > 0:
		return fmt.Sprintf("★ %.0f", n)
	}
	return ""
}

func shortSHA(s string) string {
	if len(s) > 7 {
		return s[:7]
	}
	return s
}

func (m Progress) target() string {
	h := m.harness
	name := h.Repo
	if name == "" {
		name = h.Harness
	}
	parts := []string{Ink.Render(name)}
	for _, p := range []string{stars(h.Stars), h.Lang, shortSHA(h.Commit)} {
		if p != "" {
			parts = append(parts, Muted.Render(p))
		}
	}
	right := Dim.Render(clock(time.Since(m.start)))
	return "  " + Spread(m.width, strings.Join(parts, Faint.Render("  ·  ")), right) + "\n"
}

func num(d map[string]any, k string) int {
	if v, ok := d[k].(float64); ok {
		return int(v)
	}
	return 0
}

func plural(n int, one, many string) string {
	if n == 1 {
		return fmt.Sprintf("%d %s", n, one)
	}
	return fmt.Sprintf("%d %s", n, many)
}

// detailText says what a finished step produced, in the step's own terms.
func detailText(r *row) string {
	d := r.detail
	switch r.key {
	case "fetch":
		if c, ok := d["commit"].(string); ok {
			return Muted.Render("pinned " + shortSHA(c))
		}
		return Muted.Render("pinned")
	case "triage":
		return Muted.Render(plural(num(d, "upstream_hits"), "upstream hit", "upstream hits"))
	case "verify":
		return Cold.Render(fmt.Sprintf("%d keep", num(d, "keep"))) + Faint.Render(" · ") +
			Dim.Render(fmt.Sprintf("%d reject", num(d, "reject")))
	case "repro":
		n, t := num(d, "reproduced"), num(d, "total")
		style := Cold
		if n == 0 {
			style = Muted
		}
		return style.Render(fmt.Sprintf("%d/%d reproduced", n, t))
	case "measure":
		if num(d, "measured") == 0 {
			return Muted.Render("nothing measurable")
		}
		cost, _ := d["cost_usd"].(float64)
		delta, _ := d["weighted_delta"].(float64)
		return Hot.Render(fmt.Sprintf("Δ %s tok", commas(delta))) + Faint.Render(" · ") + Dim.Render(fmt.Sprintf("$%.3f", cost))
	}
	text := plural(num(d, "candidates"), "candidate", "candidates")
	if u := num(d, "unverified"); u > 0 {
		return Body.Render(text) + Dim.Render(fmt.Sprintf(" · %d bad citation", u))
	}
	return Body.Render(text)
}

func commas(v float64) string {
	s := fmt.Sprintf("%.0f", v)
	neg := strings.HasPrefix(s, "-")
	s = strings.TrimPrefix(s, "-")
	var out []string
	for len(s) > 3 {
		out = append([]string{s[len(s)-3:]}, out...)
		s = s[:len(s)-3]
	}
	out = append([]string{s}, out...)
	if neg {
		return "-" + strings.Join(out, ",")
	}
	return strings.Join(out, ",")
}

var spinner = []string{"⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"}

func (m Progress) stageLine(r *row) string {
	info, ok := stageInfo[r.key]
	if !ok {
		info = [2]string{r.key, ""}
	}
	label := info[0] + strings.Repeat(" ", max(labelW-len(info[0]), 1))
	var spine, mark, mid, right string
	switch r.status {
	case "done":
		spine, mark = Cold.Render("┃"), Cold.Render("✓")
		mid = Body.Render(label) + detailText(r)
		if r.cached {
			right = Faint.Render("cached")
		} else if !r.started.IsZero() {
			right = Dim.Render(clock(r.ended.Sub(r.started)))
		}
	case "running":
		heat := 0.45 + 0.2*float64((m.frame/3)%2)
		spine = lipgloss.NewStyle().Foreground(Heat(heat)).Render("┃")
		mark = Warm.Render(spinner[m.frame%len(spinner)])
		barW := min(max(m.width/4, 12), 30)
		var bar, note string
		if r.total > 0 {
			bar = Bar(barW, float64(r.done)/float64(r.total))
			note = Muted.Render(fmt.Sprintf(" %d/%d ", r.done, r.total))
		} else {
			bar = Sweep(barW, m.frame)
			note = " "
		}
		room := m.width - 6 - labelW - barW - lipgloss.Width(note) - 8
		item := Dim.Render(Clip(r.item, room))
		if r.item == "" {
			item = Dim.Render(Clip(info[1], room))
		}
		mid = Ink.Render(label) + bar + note + item
		right = Muted.Render(clock(time.Since(r.started)))
	case "error":
		spine, mark = Hot.Render("┃"), Hot.Render("✕")
		mid = Body.Render(label) + Hot.Render(Clip(r.err, m.width-labelW-20))
	case "skipped":
		spine, mark = Faint.Render("╎"), Faint.Render("–")
		mid = Dim.Render(label) + Faint.Render("skipped")
	default:
		spine, mark = Faint.Render("╎"), Faint.Render("·")
		mid = Dim.Render(label) + Faint.Render(info[1])
	}
	return "  " + Spread(m.width, spine+" "+mark+" "+mid, right)
}

// funnel shows how the leads narrow, stage by stage; it is the whole method in one line.
func (m Progress) funnel() string {
	var parts []string
	add := func(n int, label string, style lipgloss.Style) {
		parts = append(parts, style.Render(fmt.Sprintf("%d", n))+" "+Dim.Render(label))
	}
	for _, r := range m.rows {
		if r.status != "done" {
			continue
		}
		switch r.key {
		case "single":
			add(num(r.detail, "candidates"), "leads", Body)
		case "single+deep":
			add(num(r.detail, "candidates"), "traced", Body)
		case "verify":
			add(num(r.detail, "keep"), "kept", Cold)
		case "repro":
			add(num(r.detail, "reproduced"), "reproduced", Cold)
		case "measure":
			add(num(r.detail, "measured"), "confirmed", Hot)
		}
	}
	if len(parts) == 0 {
		return ""
	}
	return "  " + Faint.Render("funnel  ") + strings.Join(parts, Faint.Render("  ›  ")) + "\n"
}

func (m Progress) View() string {
	var sb strings.Builder
	sb.WriteString("\n" + Header(m.width, m.frame))
	if m.harness.Type == "" {
		sb.WriteString("\n  " + Warm.Render(spinner[m.frame%len(spinner)]) + " " + Dim.Render("starting the pipeline…") + "\n")
		return sb.String()
	}
	sb.WriteString(m.target() + "\n")
	for _, r := range m.rows {
		sb.WriteString(m.stageLine(r) + "\n")
	}
	sb.WriteString("\n" + m.funnel())
	if m.wait != nil {
		until := time.Unix(int64(m.wait.Until), 0)
		sb.WriteString("\n  " + Warm.Render("◷ usage limit") + Dim.Render(fmt.Sprintf("  resuming at %s (in %s)",
			until.Format("15:04"), clock(time.Until(until)))) + "\n")
	}
	if m.Canceled {
		sb.WriteString("\n  " + Warm.Render("stopping…") + Dim.Render(" finished sessions are kept; rerun to resume") + "\n")
	} else {
		sb.WriteString("\n  " + Faint.Render("ctrl-c to stop · rerun the same command to resume") + "\n")
	}
	return sb.String()
}
