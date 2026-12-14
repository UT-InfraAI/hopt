package ui

import (
	"fmt"
	"strings"

	"github.com/charmbracelet/huh"
	"github.com/charmbracelet/lipgloss"

	"github.com/UT-InfraAI/hopt/cli/internal/backend"
)

// Findings renders every surviving lead across runs, strongest evidence first.
func Findings(width int, items []backend.Outcome) string {
	var sb strings.Builder
	sb.WriteString("\n" + Header(width, -1))
	counts := map[string]int{}
	for _, o := range items {
		counts[o.Status]++
	}
	var tally []string
	for _, s := range StatusOrder {
		if counts[s] > 0 {
			_, label, style := verdict(s)
			tally = append(tally, style.Render(fmt.Sprintf("%d %s", counts[s], strings.ToLower(label))))
		}
	}
	sb.WriteString("  " + Spread(width, Ink.Render("findings"), strings.Join(tally, Faint.Render(" · "))) + "\n")
	sb.WriteString("  " + HeavyRule(width) + "\n")
	if len(items) == 0 {
		sb.WriteString("\n  " + Muted.Render("No matching leads. Use hopt status to check the latest scan.") + "\n")
	}
	sb.WriteString(Outcomes(width, items, true))
	sb.WriteString("  " + Faint.Render("hopt findings --all shows ruled-out and unchecked leads") + "\n")
	return sb.String() + "\n"
}

// RunStatus is the shape `hopt.sweep status --json` prints.
type RunStatus struct {
	ID        string `json:"id"`
	Dir       string `json:"dir"`
	Harnesses []struct {
		Name   string            `json:"name"`
		Repo   string            `json:"repo"`
		Stars  float64           `json:"stars"`
		Steps  map[string]string `json:"steps"`
		Errors map[string]string `json:"errors"`
	} `json:"harnesses"`
}

var stepOrder = []string{"single", "single+deep", "triage", "verify", "repro", "measure"}

// Status renders one run as a row of stage cells per harness.
func Status(width int, rs RunStatus) string {
	var sb strings.Builder
	sb.WriteString("\n" + Header(width, -1))
	sb.WriteString("  " + Spread(width, Ink.Render(rs.ID), Dim.Render(rs.Dir)) + "\n\n")
	var legend []string
	for _, s := range stepOrder {
		legend = append(legend, Dim.Render(stageInfo[s][0]))
	}
	sb.WriteString("  " + strings.Repeat(" ", 34) + strings.Join(legend, " ") + "\n")
	for _, h := range rs.Harnesses {
		name := h.Repo
		if name == "" {
			name = h.Name
		}
		var cells []string
		for _, s := range stepOrder {
			label := stageInfo[s][0]
			cell := Faint.Render("·")
			switch h.Steps[s] {
			case "done":
				cell = Cold.Render("■")
			case "error":
				cell = Hot.Render("✕")
			}
			cells = append(cells, cell+strings.Repeat(" ", len(label)))
		}
		sb.WriteString("  " + Body.Render(fmt.Sprintf("%-34s", Clip(name, 33))) + strings.Join(cells, "") + "\n")
		for step, msg := range h.Errors {
			sb.WriteString("    " + Hot.Render("✕ "+step) + Dim.Render("  "+Clip(msg, width-len(step)-8)) + "\n")
		}
	}
	return sb.String() + "\n"
}

// Check is one doctor line.
type Check struct {
	Name, Detail string
	OK, Optional bool
}

func Doctor(width int, checks []Check) string {
	var sb strings.Builder
	sb.WriteString("\n" + Header(width, -1))
	sb.WriteString("  " + Ink.Render("doctor") + "\n\n")
	for _, c := range checks {
		mark := Cold.Render("✓")
		if !c.OK && c.Optional {
			mark = Warm.Render("!")
		} else if !c.OK {
			mark = Hot.Render("✕")
		}
		sb.WriteString("  " + mark + " " + Body.Render(fmt.Sprintf("%-18s", c.Name)) + Dim.Render(Clip(c.Detail, width-24)) + "\n")
	}
	return sb.String() + "\n"
}

// FormTheme dresses huh prompts in the thermal language: a cold rail marks the focused field.
func FormTheme() *huh.Theme {
	t := huh.ThemeBase()
	t.Focused.Base = t.Focused.Base.BorderStyle(lipgloss.ThickBorder()).BorderLeft(true).
		BorderForeground(cold).PaddingLeft(1)
	t.Focused.Title = Ink
	t.Focused.Description = Dim
	t.Focused.ErrorIndicator = Hot.SetString(" ✕")
	t.Focused.ErrorMessage = Hot
	t.Focused.TextInput.Prompt = Cold
	t.Focused.TextInput.Cursor = Warm
	t.Focused.TextInput.Placeholder = Faint
	t.Focused.TextInput.Text = Body
	t.Focused.SelectedOption = Cold
	t.Focused.SelectSelector = Cold.SetString("› ")
	t.Focused.SelectedPrefix = Cold.SetString("■ ")
	t.Focused.UnselectedPrefix = Faint.SetString("□ ")
	t.Focused.UnselectedOption = Muted
	t.Focused.MultiSelectSelector = Cold.SetString("› ")
	t.Focused.FocusedButton = lipgloss.NewStyle().Foreground(lipgloss.AdaptiveColor{Light: "#FFFFFF", Dark: "#1C1917"}).Background(cold).Padding(0, 1)
	t.Focused.BlurredButton = Muted.Padding(0, 1)
	t.Blurred = t.Focused
	t.Blurred.Base = t.Focused.Base.BorderForeground(lipgloss.AdaptiveColor{Light: "#D6D3D1", Dark: "#44403C"})
	t.Blurred.Title = Muted
	return t
}
