// Package backend runs the Python pipeline (python3 -m hopt.sweep) and decodes its JSON-lines events.
package backend

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
)

// Event is one line of the pipeline's progress stream. Fields are a union over event types.
type Event struct {
	Type     string         `json:"type"`
	At       float64        `json:"at"`
	Harness  string         `json:"harness"`
	Stage    string         `json:"stage"`
	Status   string         `json:"status"`
	Cached   bool           `json:"cached"`
	Error    string         `json:"error"`
	Detail   map[string]any `json:"detail"`
	Done     int            `json:"done"`
	Total    int            `json:"total"`
	Item     string         `json:"item"`
	Repo     string         `json:"repo"`
	Stars    float64        `json:"stars"`
	Lang     string         `json:"language"`
	Commit   string         `json:"commit"`
	Steps    []string       `json:"steps"`
	ID       string         `json:"id"`
	Dir      string         `json:"dir"`
	Out      string         `json:"out"`
	Measure  bool           `json:"measure"`
	Seconds  float64        `json:"seconds"`
	Until    float64        `json:"until"`
	Outcomes []Outcome      `json:"outcomes"`
	Errors   map[string]any `json:"errors"`
}

// Outcome is one candidate's furthest stage and its evidence.
type Outcome struct {
	ID            string             `json:"id"`
	Title         string             `json:"title"`
	Kind          string             `json:"kind"`
	Status        string             `json:"status"`
	Reason        string             `json:"reason"`
	Upstream      string             `json:"upstream"`
	UpstreamRef   string             `json:"upstream_ref"`
	Reachable     string             `json:"reachable"`
	Intended      string             `json:"intended"`
	Mechanism     string             `json:"mechanism"`
	Reproduced    string             `json:"reproduced"`
	WeightedDelta float64            `json:"weighted_delta"`
	Headline      string             `json:"headline"`
	Weighted      map[string]float64 `json:"weighted"`
	Model         string             `json:"model"`
	MeasureNote   string             `json:"measure_note"`
	Value         string             `json:"value"`
	Breakeven     int                `json:"breakeven"`
	Quality       *bool              `json:"quality"`
	Totals        map[string]Tokens  `json:"totals"`
	Run           string             `json:"run"`
	HarnessName   string             `json:"harness"`
	Repo          string             `json:"repo"`
	Stars         float64            `json:"stars"`
	Source        string             `json:"source"`
}

// Tokens is one measured arm's token mix.
type Tokens struct {
	Input  float64 `json:"input"`
	Write  float64 `json:"write"`
	Read   float64 `json:"read"`
	Output float64 `json:"output"`
}

// Root finds the repository holding the Python pipeline: $HOPT_HOME, then the directory ancestors above the
// installed executable (cli/bin/hopt), and only as a fallback the working directory and its parents.
// Checking the executable before cwd prevents an untrusted target repository from shadowing hopt/sweep.py.
func Root() (string, error) {
	isRoot := func(dir string) bool {
		_, err := os.Stat(filepath.Join(dir, "hopt", "sweep.py"))
		return err == nil
	}
	if home := os.Getenv("HOPT_HOME"); home != "" && isRoot(home) {
		return home, nil
	}
	if exe, err := os.Executable(); err == nil {
		if real, err := filepath.EvalSymlinks(exe); err == nil {
			exe = real
		}
		for dir, i := filepath.Dir(exe), 0; i < 4; dir, i = filepath.Dir(dir), i+1 {
			if isRoot(dir) {
				return dir, nil
			}
		}
	}
	if wd, err := os.Getwd(); err == nil {
		for dir := wd; ; dir = filepath.Dir(dir) {
			if isRoot(dir) {
				return dir, nil
			}
			if filepath.Dir(dir) == dir {
				break
			}
		}
	}
	return "", errors.New("cannot find the HOpt pipeline; run inside the repository or set HOPT_HOME")
}

// Python returns the configured Python executable ($HOPT_PYTHON or python3).
func Python() string {
	if p := os.Getenv("HOPT_PYTHON"); p != "" {
		return p
	}
	return "python3"
}

// Module builds `python3 -m <module> args...` in the repository root.
func Module(ctx context.Context, root, module string, args ...string) *exec.Cmd {
	cmd := exec.CommandContext(ctx, Python(), append([]string{"-m", module}, args...)...)
	cmd.Dir = root
	cmd.Env = append(os.Environ(), "PYTHONUNBUFFERED=1")
	return cmd
}

// Command builds `python3 -m hopt.sweep args...` in the repository root.
func Command(ctx context.Context, root string, args ...string) *exec.Cmd {
	cmd := exec.CommandContext(ctx, Python(), append([]string{"-m", "hopt.sweep"}, args...)...)
	cmd.Dir = root
	cmd.Env = append(os.Environ(), "PYTHONUNBUFFERED=1")
	return cmd
}

// Run is a live pipeline process: Events closes when it exits, then Wait reports how.
type Run struct {
	Events <-chan Event
	Log    string
	cmd    *exec.Cmd
	done   chan error
}

// Start launches the pipeline with --events; stderr goes to a log file so it never tears the TUI.
func Start(root string, args ...string) (*Run, error) {
	logDir := filepath.Join(root, "runs", ".logs")
	if err := os.MkdirAll(logDir, 0o755); err != nil {
		return nil, err
	}
	logFile, err := os.CreateTemp(logDir, "hopt-*.log")
	if err != nil {
		return nil, err
	}
	cmd := Command(context.Background(), root, append(args, "--events")...)
	cmd.Stderr = logFile
	// Own process group, so Ctrl-C reaches the pipeline through Interrupt rather than the terminal,
	// and the pipeline's own KeyboardInterrupt handling keeps finished sessions.
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	events := make(chan Event, 64)
	r := &Run{Events: events, Log: logFile.Name(), cmd: cmd, done: make(chan error, 1)}
	go func() {
		scanner := bufio.NewScanner(out)
		scanner.Buffer(make([]byte, 1<<20), 1<<24)
		for scanner.Scan() {
			var ev Event
			if json.Unmarshal(scanner.Bytes(), &ev) == nil && ev.Type != "" {
				events <- ev
			}
		}
		close(events)
		r.done <- cmd.Wait()
		logFile.Close()
	}()
	return r, nil
}

// Interrupt asks the pipeline to stop (SIGINT to its process group); finished sessions stay on disk.
func (r *Run) Interrupt() {
	if r.cmd.Process != nil {
		_ = syscall.Kill(-r.cmd.Process.Pid, syscall.SIGINT)
	}
}

// Wait returns the process exit error once Events has closed.
func (r *Run) Wait() error { return <-r.done }

// JSON runs a pipeline subcommand that prints JSON and decodes it into v.
func JSON(root string, v any, args ...string) error {
	cmd := Command(context.Background(), root, args...)
	out, err := cmd.Output()
	if err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			return fmt.Errorf("%s", string(exit.Stderr))
		}
		return err
	}
	return json.Unmarshal(out, v)
}
