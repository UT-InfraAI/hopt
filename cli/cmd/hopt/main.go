// Command hopt finds prompt-cache defects in agent harnesses: it drives the Python pipeline
// (python3 -m hopt.sweep) and renders its progress and results.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/huh"
	"github.com/charmbracelet/x/term"

	"github.com/UT-InfraAI/hopt/cli/internal/backend"
	"github.com/UT-InfraAI/hopt/cli/internal/ui"
)

const usage = `HOpt - inspect prompt caching in an agent harness

  hopt                         choose a repository for a live investigation
  hopt scan OWNER/REPO         run one scan using Claude Code
  hopt watch OWNER/REPO        run multiple rounds and open the live UI
  hopt status [RUN_ID]         check a scan (default: most recent)
  hopt findings [--all]        review leads from local scans
  hopt report RUN_ID [--open]  build a scan's HTML report
  hopt doctor                  check local tools and sign-in status
  hopt config set anthropic-key FILE
  hopt config show             show the configuration path and settings

Use hopt scan --help or hopt watch --help for options.
Both modes use agent sessions. Only watch requires paid replay.
`

const scanUsage = `Usage: hopt scan OWNER/REPO [options]

Use a repository root URL or OWNER/REPO for the default branch.
Use the name from harnesses.json for its listed commit.
Claude Code sessions count toward your usage. Paid replay is off by default.

  --commit SHA     check a specific full commit SHA
  --id NAME        name a scan or resume it at the same commit
  --no-deep        skip the second pass over candidate groups
  --no-verify      stop after detection
  --measure        enable paid Anthropic replay using the configured key
  --no-measure     explicitly skip paid replay (default)
  --keep-checkout  keep the target checkout after the scan
  --plain          print lines instead of an interactive progress view

The default scan ID includes the repository, date and commit.
Repeat a scan with a different --id to run all stages again.
`

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "\n  "+ui.Hot.Render("✕ ")+ui.Body.Render(err.Error())+"\n")
		os.Exit(1)
	}
}

func width() int {
	cols, _ := ui.TermSize()
	return ui.Fit(cols)
}

func isTTY() bool { return term.IsTerminal(os.Stdout.Fd()) && term.IsTerminal(os.Stdin.Fd()) }

func run(args []string) error {
	root, err := backend.Root()
	if err != nil {
		return err
	}
	if len(args) == 0 {
		if !isTTY() {
			fmt.Print(usage)
			return nil
		}
		return guided(root)
	}
	switch args[0] {
	case "watch":
		return watch(root, args[1:])
	case "scan":
		return scan(root, args[1:])
	case "status":
		return status(root, args[1:])
	case "findings":
		return findings(root, args[1:])
	case "report":
		return report(root, args[1:])
	case "doctor":
		checks := doctor(root)
		fmt.Print(ui.Doctor(width(), checks))
		for _, c := range checks {
			if !c.OK && !c.Optional {
				return errors.New("one or more required dependencies failed doctor checks")
			}
		}
		return nil
	case "config":
		return configure(args[1:])
	case "help", "-h", "--help":
		fmt.Print(usage)
		return nil
	}
	if strings.Contains(args[0], "/") {
		return scan(root, args)
	}
	return fmt.Errorf("unknown command %q (try hopt help)", args[0])
}

// config holds only paths and preferences; the key itself stays in the file it points to.
type config struct {
	AnthropicKeyFile string `json:"anthropic_key_file,omitempty"`
}

func configPath() string {
	dir, err := os.UserConfigDir()
	if xdg := os.Getenv("XDG_CONFIG_HOME"); xdg != "" {
		dir = xdg
	} else if home, herr := os.UserHomeDir(); herr == nil {
		dir = filepath.Join(home, ".config")
	} else if err != nil {
		dir = "."
	}
	return filepath.Join(dir, "hopt", "config.json")
}

// loadConfig reads the config file; with no key configured it falls back to anthropic.key next to it,
// so a key dropped there works without any setup command.
func loadConfig() config {
	var c config
	if raw, err := os.ReadFile(configPath()); err == nil {
		_ = json.Unmarshal(raw, &c)
	}
	if c.AnthropicKeyFile == "" {
		fallback := filepath.Join(filepath.Dir(configPath()), "anthropic.key")
		if _, err := os.Stat(fallback); err == nil {
			c.AnthropicKeyFile = fallback
		}
	}
	return c
}

func validateKeyFile(path string) error {
	if path == "" {
		return errors.New("set a key file with hopt config set anthropic-key FILE")
	}
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() {
		return fmt.Errorf("expected an Anthropic key in a regular file at %s", path)
	}
	if info.Mode().Perm()&0o077 != 0 {
		return fmt.Errorf("key file must be private (chmod 600 %q)", path)
	}
	data, err := os.ReadFile(path)
	if err != nil || strings.TrimSpace(string(data)) == "" {
		return fmt.Errorf("cannot read a nonempty key from %s", path)
	}
	return nil
}

func configure(args []string) error {
	if len(args) == 3 && args[0] == "set" && args[1] == "anthropic-key" {
		path, err := filepath.Abs(args[2])
		if err != nil {
			return err
		}
		if err := validateKeyFile(path); err != nil {
			return err
		}
		c := loadConfig()
		c.AnthropicKeyFile = path
		raw, _ := json.MarshalIndent(c, "", "  ")
		if err := os.MkdirAll(filepath.Dir(configPath()), 0o700); err != nil {
			return err
		}
		if err := os.WriteFile(configPath(), raw, 0o600); err != nil {
			return err
		}
		fmt.Println("\n  " + ui.Cold.Render("✓") + " " + ui.Body.Render("Anthropic API key file set") + ui.Dim.Render("  "+path) + "\n")
		return nil
	}
	if len(args) == 1 && args[0] == "show" {
		raw, _ := json.MarshalIndent(loadConfig(), "", "  ")
		fmt.Printf("%s\n%s\n", configPath(), raw)
		return nil
	}
	return errors.New("usage: hopt config set anthropic-key <file> | hopt config show")
}

// A configured key never opts a scan into paid measurement.
func scanArgs(args []string) ([]string, bool, error) {
	fs := flag.NewFlagSet("scan", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	commit := fs.String("commit", "", "commit SHA")
	id := fs.String("id", "", "run ID")
	noDeep := fs.Bool("no-deep", false, "skip deep pass")
	noVerify := fs.Bool("no-verify", false, "detection only")
	measure := fs.Bool("measure", false, "enable paid replay")
	noMeasure := fs.Bool("no-measure", false, "skip paid replay")
	keep := fs.Bool("keep-checkout", false, "keep checkout")
	plain := fs.Bool("plain", false, "line output")

	// flag.Parse stops at the first positional argument. Parse both sides of
	// the repository and reject any unconsumed tokens before starting work.
	if err := fs.Parse(args); err != nil {
		return nil, false, err
	}
	target := fs.Arg(0)
	if target == "" || strings.HasPrefix(target, "-") {
		return nil, false, errors.New("expected a GitHub repository (try hopt scan --help)")
	}
	if err := fs.Parse(fs.Args()[1:]); err != nil {
		return nil, false, err
	}
	if fs.NArg() != 0 {
		return nil, false, fmt.Errorf("unexpected argument %q (try hopt scan --help)", fs.Arg(0))
	}
	var invalid string
	fs.Visit(func(f *flag.Flag) {
		if f.Name == "id" || f.Name == "commit" {
			if value := f.Value.String(); value == "" || strings.HasPrefix(value, "-") {
				invalid = f.Name
			}
		}
	})
	if invalid != "" {
		return nil, false, fmt.Errorf("--%s requires a value", invalid)
	}
	if *measure && (*noMeasure || *noVerify) {
		return nil, false, errors.New("--measure cannot be combined with --no-measure or --no-verify")
	}
	pyArgs := []string{"scan", target}
	if *commit != "" {
		pyArgs = append(pyArgs, "--commit", *commit)
	}
	if *id != "" {
		pyArgs = append(pyArgs, "--id", *id)
	}
	if *noDeep {
		pyArgs = append(pyArgs, "--no-deep")
	}
	if *noVerify {
		pyArgs = append(pyArgs, "--no-verify")
	}
	if *keep {
		pyArgs = append(pyArgs, "--keep-checkout")
	}
	if *measure {
		key := loadConfig().AnthropicKeyFile
		if err := validateKeyFile(key); err != nil {
			return nil, false, err
		}
		pyArgs = append(pyArgs, "--anthropic-key-file", key)
	}
	return pyArgs, *plain, nil
}

func scan(root string, args []string) error {
	pyArgs, plain, err := scanArgs(args)
	if errors.Is(err, flag.ErrHelp) {
		fmt.Print(scanUsage)
		return nil
	}
	if err != nil {
		return err
	}
	return execute(root, pyArgs, plain || !isTTY())
}

func execute(root string, pyArgs []string, plain bool) error {
	started := time.Now()
	r, err := backend.Start(root, pyArgs...)
	if err != nil {
		return err
	}
	if plain {
		return plainRun(r, started)
	}
	final, err := tea.NewProgram(ui.NewProgress(r)).Run()
	if err != nil {
		r.Interrupt()
		return err
	}
	m := final.(ui.Progress)
	exitErr := r.Wait()
	if m.Canceled {
		fmt.Println("\n  " + ui.Warm.Render("stopped") + ui.Dim.Render("  finished sessions are kept; rerun the same command to resume") + "\n")
		return nil
	}
	if m.Summary != nil {
		dir := ""
		if m.Done != nil {
			dir = m.Done.Dir
		}
		fmt.Print(ui.Summary(width(), *m.Summary, dir, time.Since(started)))
		fmt.Println()
	}
	if exitErr != nil {
		return scanFailure(exitErr, r.Log)
	}
	return nil
}

// plainRun prints one line per event for pipes, CI and logs.
func plainRun(r *backend.Run, started time.Time) error {
	var summary *backend.Event
	for ev := range r.Events {
		switch ev.Type {
		case "run":
			fmt.Printf("run %s (paid replay enabled: %t)\n", ev.ID, ev.Measure)
		case "done":
			fmt.Printf("report: hopt report %s --open\n", ev.ID)
		case "harness":
			fmt.Printf("harness %s %s\n", ev.Repo, ev.Commit)
		case "stage":
			note := ev.Error
			if ev.Detail != nil {
				detail, _ := json.Marshal(ev.Detail)
				note = strings.TrimSpace(string(detail) + " " + ev.Error)
			}
			if ev.Cached {
				note = "cached " + note
			}
			fmt.Printf("  %-12s %-8s %s\n", ev.Stage, ev.Status, note)
		case "progress":
			fmt.Printf("  %-12s %d/%d %s\n", ev.Stage, ev.Done, ev.Total, ev.Item)
		case "wait":
			fmt.Printf("  usage limit: waiting %.0f min\n", ev.Seconds/60)
		case "summary":
			e := ev
			summary = &e
		}
	}
	exitErr := r.Wait()
	if summary != nil {
		for _, o := range summary.Outcomes {
			fmt.Printf("%-10s %s\n", o.Status, o.Title)
		}
	}
	fmt.Printf("elapsed %s\n", time.Since(started).Round(time.Second))
	if exitErr != nil {
		return scanFailure(exitErr, r.Log)
	}
	return nil
}

func scanFailure(err error, log string) error {
	// Show the CLI's own diagnostic. Keep agent logs and tracebacks in the file.
	if data, readErr := os.ReadFile(log); readErr == nil {
		for _, line := range strings.Split(string(data), "\n") {
			if _, reason, ok := strings.Cut(line, "hopt.sweep: error: "); ok {
				return fmt.Errorf("%s\n  log: %s", reason, log)
			}
		}
	}
	return fmt.Errorf("scan failed (%v), see %s", err, log)
}

func status(root string, args []string) error {
	var rs ui.RunStatus
	if err := backend.JSON(root, &rs, append([]string{"status", "--json"}, args...)...); err != nil {
		return err
	}
	fmt.Print(ui.Status(width(), rs))
	return nil
}

func findings(root string, args []string) error {
	var items []backend.Outcome
	if err := backend.JSON(root, &items, append([]string{"findings", "--json"}, args...)...); err != nil {
		return err
	}
	fmt.Print(ui.Findings(width(), items))
	return nil
}

func report(root string, args []string) error {
	if len(args) == 0 || len(args) > 2 || (len(args) == 2 && args[1] != "--open") {
		return errors.New("usage: hopt report <run> [--open]")
	}
	out, err := backend.Command(context.Background(), root, "report", args[0]).Output()
	if err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			return fmt.Errorf("report failed: %s", strings.TrimSpace(string(exit.Stderr)))
		}
		return fmt.Errorf("report failed: %v", err)
	}
	path := strings.TrimSpace(string(out))
	fmt.Println("\n  " + ui.Thermal("→", false) + " " + ui.Body.Render(path) + "\n")
	if len(args) > 1 && args[1] == "--open" {
		return exec.Command(opener(), path).Run()
	}
	return nil
}

// opener is the command that opens a file with the desktop's default application.
func opener() string {
	if runtime.GOOS == "darwin" {
		return "open"
	}
	return "xdg-open"
}

func doctor(root string) []ui.Check {
	probe := func(name string, args ...string) (bool, string) {
		out, err := exec.Command(name, args...).CombinedOutput()
		line := strings.TrimSpace(strings.SplitN(string(out), "\n", 2)[0])
		return err == nil, line
	}
	var checks []ui.Check
	py := backend.Python()
	ok, line := probe(py, "-c", "import platform, sys; print('Python', platform.python_version()); sys.exit(sys.version_info < (3, 12))")
	if !ok {
		line = strings.TrimSpace(line + " (requires Python 3.12+)")
	}
	checks = append(checks, ui.Check{Name: "python", OK: ok, Detail: line})
	ok, line = probe("git", "--version")
	checks = append(checks, ui.Check{Name: "git", OK: ok, Detail: line})
	ok, line = probe("claude", "--version")
	checks = append(checks, ui.Check{Name: "claude CLI", OK: ok, Detail: line})
	if ok {
		// Auth output may include account information. Only report the login state.
		data, err := exec.Command("claude", "auth", "status", "--json").Output()
		var auth struct {
			LoggedIn bool `json:"loggedIn"`
		}
		signedIn := err == nil && json.Unmarshal(data, &auth) == nil && auth.LoggedIn
		message := "sign-in unconfirmed (check claude auth status)"
		if signedIn {
			message = "signed in"
		}
		checks = append(checks, ui.Check{Name: "claude login", OK: signedIn, Detail: message})
	}
	ok, line = probe("gh", "auth", "status")
	if ok {
		line = "authenticated"
	}
	checks = append(checks, ui.Check{Name: "gh", OK: ok, Detail: line})
	ok, line = probe("docker", "info", "--format", "{{.ServerVersion}}")
	if ok {
		line = "daemon " + line
	} else {
		line = "daemon not running (needed for reproduce)"
	}
	checks = append(checks, ui.Check{Name: "docker", OK: ok, Detail: line})
	// A key file only: exporting ANTHROPIC_API_KEY would also move detection's claude sessions onto API billing.
	key := loadConfig().AnthropicKeyFile
	detail := "private, nonempty file (API access untested)"
	keyErr := validateKeyFile(key)
	if key == "" {
		detail = "not set (required by watch and scan --measure)"
	} else if keyErr != nil {
		detail = keyErr.Error()
	}
	checks = append(checks, ui.Check{Name: "Anthropic API key", Optional: key == "",
		OK: keyErr == nil, Detail: detail})
	webDist := filepath.Join(root, "web", "dist", "index.html")
	_, webErr := os.Stat(webDist)
	webDetail := "built"
	if webErr != nil {
		webDetail = "not built (run: cd web && npm ci && npm run build)"
	}
	checks = append(checks, ui.Check{Name: "web UI", Optional: true, OK: webErr == nil, Detail: webDetail})
	checks = append(checks, ui.Check{Name: "pipeline", OK: true, Detail: root})
	return checks
}

// watch runs hopt's loop on a repository: hopt.web start asks before spending, then serves the live page and
// opens it, while the run continues in the background after the page is closed.
func watch(root string, args []string) error {
	if len(args) == 1 && (args[0] == "-h" || args[0] == "--help") {
		cmd := backend.Module(context.Background(), root, "hopt.web", "start", "--help")
		cmd.Env = append(cmd.Env, "HOPT_CLI_HELP=1")
		cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
		return cmd.Run()
	}
	if len(args) == 0 || !looksLikeRepo(args[0]) {
		return errors.New("usage: hopt watch <owner/repo | github url> [--rounds N] [--api-usd USD] [--yes]")
	}
	pyArgs := append([]string{"start"}, args...)
	hasKey := false
	for _, arg := range args {
		if arg == "--key-file" || strings.HasPrefix(arg, "--key-file=") {
			hasKey = true
		}
	}
	if key := loadConfig().AnthropicKeyFile; key != "" && !hasKey {
		pyArgs = append(pyArgs, "--key-file", key)
	}
	cmd := backend.Module(context.Background(), root, "hopt.web", pyArgs...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	return cmd.Run()
}

// guided is the default entry: paste a GitHub link, press enter, and hopt runs its loop on it and opens the live
// page. Flags may follow the link ("owner/repo --rounds 3"). An empty line or ctrl-c quits.
func guided(root string) error {
	fmt.Print("\n" + ui.Header(width(), -1))
	for {
		var line string
		input := huh.NewInput().
			Title("GitHub link").
			Description("paste a repository URL or owner/repo; flags may follow, e.g. --rounds 3; empty to quit").
			Placeholder("https://github.com/earendil-works/pi").
			Value(&line).
			Validate(func(s string) error {
				fields := strings.Fields(s)
				if len(fields) == 0 {
					return nil
				}
				if !looksLikeRepo(fields[0]) {
					return errors.New("not a GitHub repository link")
				}
				return nil
			})
		if err := huh.NewForm(huh.NewGroup(input)).WithTheme(ui.FormTheme()).WithShowHelp(false).Run(); err != nil {
			if errors.Is(err, huh.ErrUserAborted) {
				return nil
			}
			return err
		}
		fields := strings.Fields(line)
		if len(fields) == 0 {
			return nil
		}
		if err := watch(root, fields); err != nil {
			fmt.Fprintln(os.Stderr, "\n  "+ui.Hot.Render("✕ ")+ui.Body.Render(err.Error())+"\n")
		}
	}
}

// looksLikeRepo accepts github.com URLs, owner/repo, and bare names (resolved against harnesses.json).
func looksLikeRepo(s string) bool {
	s = strings.TrimSuffix(strings.TrimSpace(s), "/")
	if strings.HasPrefix(s, "http://") || strings.HasPrefix(s, "https://") || strings.HasPrefix(s, "github.com/") {
		rest := s[strings.Index(s, "github.com/")+len("github.com/"):]
		return strings.Contains(s, "github.com/") && len(strings.Split(rest, "/")) >= 2 && strings.Split(rest, "/")[1] != ""
	}
	return s != "" && !strings.ContainsAny(s, " \t") && !strings.HasPrefix(s, "-")
}
