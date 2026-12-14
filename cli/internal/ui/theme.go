// Package ui draws every HOpt surface in one visual language: "thermal".
//
// Color is data, not decoration. A prompt cache is cold when it is read back (cheap), warm when it is
// written, and hot when it misses and the provider re-processes the prefix (expensive). The tool hunts the
// spots where a harness runs hot, so the same three temperatures mark progress, verdicts, and the measured
// token mix of every finding.
package ui

import (
	"os"
	"strings"

	"github.com/charmbracelet/lipgloss"
	"github.com/charmbracelet/x/term"
	"github.com/lucasb-eyer/go-colorful"
	"github.com/muesli/termenv"
)

const margin = 2

// Fit turns a terminal width into the content width, leaving a margin on each side.
func Fit(cols int) int { return max(cols-2*margin, 20) }

// TermSize reports the terminal geometry for surfaces drawn outside bubbletea.
func TermSize() (int, int) {
	w, h, err := term.GetSize(os.Stdout.Fd())
	if err != nil || w <= 0 {
		return 100, 30
	}
	return w, h
}

// Temperatures. Cold reads, warm writes, hot misses. Each has a darker twin for light terminals, where
// the bright dark-mode tints wash out against white.
var (
	cold = lipgloss.AdaptiveColor{Light: "#0F766E", Dark: "#2DD4BF"}
	warm = lipgloss.AdaptiveColor{Light: "#B45309", Dark: "#FACC15"}
	hot  = lipgloss.AdaptiveColor{Light: "#E11D48", Dark: "#F43F5E"}
)

// The thermal ramp runs cold to hot; it only ever appears where "how hot" is the point.
var (
	rampDark  = []string{"#38BDF8", "#2DD4BF", "#FACC15", "#FB923C", "#F43F5E"}
	rampLight = []string{"#0284C7", "#0F766E", "#B45309", "#EA580C", "#E11D48"}
	darkRamp  = toColors(rampDark)
	lightRamp = toColors(rampLight)
	isDark    = detectDark()
)

// detectDark asks the terminal, unless HOPT_THEME=light|dark overrides a wrong answer.
func detectDark() bool {
	switch os.Getenv("HOPT_THEME") {
	case "light":
		lipgloss.SetHasDarkBackground(false)
		return false
	case "dark":
		lipgloss.SetHasDarkBackground(true)
		return true
	}
	return lipgloss.HasDarkBackground()
}

func toColors(hexes []string) []colorful.Color {
	out := make([]colorful.Color, len(hexes))
	for i, h := range hexes {
		out[i], _ = colorful.Hex(h)
	}
	return out
}

// Warm stone neutrals with light-terminal twins: gray with a little heat in it, so the temperatures sit
// on a surface that belongs to the same scale.
var (
	Ink   = lipgloss.NewStyle().Foreground(lipgloss.AdaptiveColor{Light: "#1C1917", Dark: "#F5F5F4"}).Bold(true)
	Body  = lipgloss.NewStyle().Foreground(lipgloss.AdaptiveColor{Light: "#292524", Dark: "#D6D3D1"})
	Muted = lipgloss.NewStyle().Foreground(lipgloss.AdaptiveColor{Light: "#57534E", Dark: "#A8A29E"})
	Dim   = lipgloss.NewStyle().Foreground(lipgloss.AdaptiveColor{Light: "#78716C", Dark: "#78716C"})
	Faint = lipgloss.NewStyle().Foreground(lipgloss.AdaptiveColor{Light: "#D6D3D1", Dark: "#44403C"})

	Cold = lipgloss.NewStyle().Foreground(cold)
	Warm = lipgloss.NewStyle().Foreground(warm)
	Hot  = lipgloss.NewStyle().Foreground(hot)
)

func trueColor() bool { return lipgloss.ColorProfile() == termenv.TrueColor }

// Heat samples the ramp at t in [0,1]: 0 is cold, 1 is hot.
func Heat(t float64) lipgloss.Color {
	t = min(max(t, 0), 1)
	hexes, ramp := rampLight, lightRamp
	if isDark {
		hexes, ramp = rampDark, darkRamp
	}
	if !trueColor() {
		switch {
		case t < 0.34:
			return lipgloss.Color(hexes[1])
		case t < 0.67:
			return lipgloss.Color(hexes[2])
		}
		return lipgloss.Color(hexes[4])
	}
	span := 1.0 / float64(len(ramp)-1)
	i := min(int(t/span), len(ramp)-2)
	local := (t - float64(i)*span) / span
	return lipgloss.Color(ramp[i].BlendLab(ramp[i+1], local).Clamped().Hex())
}

// Thermal paints s across the ramp, one step per rune.
func Thermal(s string, bold bool) string {
	runes := []rune(s)
	if len(runes) == 0 {
		return ""
	}
	var sb strings.Builder
	den := float64(max(len(runes)-1, 1))
	for i, r := range runes {
		sb.WriteString(lipgloss.NewStyle().Bold(bold).Foreground(Heat(float64(i) / den)).Render(string(r)))
	}
	return sb.String()
}

// Rule is a faint hairline; HeavyRule is the thermal masthead underline.
func Rule(width int) string { return Faint.Render(strings.Repeat("─", max(width, 0))) }

func HeavyRule(width int) string { return Thermal(strings.Repeat("━", max(width, 0)), false) }

// Spread places left and right against the two edges of width.
func Spread(width int, left, right string) string {
	gap := max(width-lipgloss.Width(left)-lipgloss.Width(right), 1)
	return left + strings.Repeat(" ", gap) + right
}

// Clip truncates plain text to n cells with an ellipsis.
func Clip(s string, n int) string {
	if n <= 1 {
		return ""
	}
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n-1]) + "…"
}

// Strip is the signature: a row of cache cells. Lit cells sit cold; the last `hot` cells run hot, the
// spot the tool exists to find. frame < 0 draws it settled; otherwise it warms in from the left.
func Strip(cells, hot, frame int) string {
	lit := cells
	if frame >= 0 {
		lit = min(frame, cells)
	}
	var sb strings.Builder
	for i := 0; i < cells; i++ {
		switch {
		case i >= lit:
			sb.WriteString(Faint.Render("▮"))
		case i >= cells-hot && (frame < 0 || frame >= cells+4):
			sb.WriteString(Hot.Render("▮"))
		case i == lit-1 && frame >= 0 && frame < cells:
			sb.WriteString(Ink.Render("▮"))
		default:
			t := 0.05 + 0.25*float64(i)/float64(max(cells-1, 1))
			sb.WriteString(lipgloss.NewStyle().Foreground(Heat(t)).Render("▮"))
		}
	}
	return sb.String()
}

// Mix renders a measured token mix as one bar: cold cells for cache reads, warm for writes, hot for
// uncached input. scale is the token count that fills the full width, so two bars share one ruler.
func Mix(width int, read, write, input, scale float64) string {
	if scale <= 0 || width <= 0 {
		return ""
	}
	// Cumulative boundaries, so rounding never adds or loses a cell across the three segments.
	edge := func(v float64) int { return min(int(v/scale*float64(width)+0.5), width) }
	r := edge(read)
	w := edge(read+write) - r
	in := edge(read+write+input) - r - w
	if input > 0 && in == 0 && r+w < width {
		in = 1
	}
	used := r + w + in
	var sb strings.Builder
	sb.WriteString(Cold.Render(strings.Repeat("▮", min(r, used))))
	sb.WriteString(Warm.Render(strings.Repeat("▮", min(w, max(used-r, 0)))))
	sb.WriteString(Hot.Render(strings.Repeat("▮", max(used-r-w, 0))))
	sb.WriteString(Faint.Render(strings.Repeat("▯", width-used)))
	return sb.String()
}

// Bar is a determinate progress bar along the spine.
func Bar(width int, frac float64) string {
	filled := int(min(max(frac, 0), 1)*float64(width) + 0.5)
	return Cold.Render(strings.Repeat("━", filled)) + Faint.Render(strings.Repeat("─", width-filled))
}

// Sweep is an indeterminate bar: a warm band crossing a cold track, for steps with no count yet.
func Sweep(width, frame int) string {
	band := max(width/5, 3)
	period := width + band
	head := frame % period
	var sb strings.Builder
	for i := 0; i < width; i++ {
		if i <= head && i > head-band {
			t := 0.35 + 0.5*float64(head-i)/float64(band)
			sb.WriteString(lipgloss.NewStyle().Foreground(Heat(1 - t)).Render("━"))
		} else {
			sb.WriteString(Faint.Render("─"))
		}
	}
	return sb.String()
}
