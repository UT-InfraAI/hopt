package main

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestLooksLikeRepo(t *testing.T) {
	for _, ok := range []string{"https://github.com/earendil-works/pi", "github.com/a/b", "a/b", "openclaw__openclaw", "https://github.com/a/b/tree/main"} {
		if !looksLikeRepo(ok) {
			t.Errorf("rejected %q", ok)
		}
	}
	for _, bad := range []string{"https://gitlab.com/a/b", "https://github.com/a", "https://github.com/", "", "-x/y", "--rounds"} {
		if looksLikeRepo(bad) {
			t.Errorf("accepted %q", bad)
		}
	}
}

// watch hands the link and flags to `python3 -m hopt.web start`, adding the configured key file.
func TestWatchPassesTheLinkFlagsAndKeyToHoptWebStart(t *testing.T) {
	dir := t.TempDir()
	out := filepath.Join(dir, "args")
	fake := filepath.Join(dir, "python")
	if err := os.WriteFile(fake, []byte("#!/bin/sh\necho \"$@\" > "+out+"\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOPT_PYTHON", fake)
	t.Setenv("XDG_CONFIG_HOME", dir)
	if err := os.MkdirAll(filepath.Join(dir, "hopt"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "hopt", "config.json"), []byte(`{"anthropic_key_file":"/k"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := watch(dir, []string{"anomalyco/opencode", "--rounds", "3"}); err != nil {
		t.Fatal(err)
	}
	got, _ := os.ReadFile(out)
	if want := "-m hopt.web start anomalyco/opencode --rounds 3 --key-file /k\n"; string(got) != want {
		t.Errorf("python got %q, want %q", got, want)
	}
	if err := watch(dir, []string{"not a repo"}); err == nil {
		t.Error("accepted a non-repository")
	}
}

func TestScanNeverChargesForUnrequestedReplay(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", dir)
	if err := os.Mkdir(filepath.Join(dir, "hopt"), 0700); err != nil {
		t.Fatal(err)
	}
	key := filepath.Join(dir, "hopt", "anthropic.key")
	if err := os.WriteFile(key, []byte("dummy"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		args []string
		paid bool
	}{
		{[]string{"o/r"}, false},
		{[]string{"--plain", "o/r", "--no-measure"}, false},
		{[]string{"--no-measure", "o/r", "--plain"}, false},
		{[]string{"o/r", "--no-measure"}, false},
		{[]string{"--id", "demo", "o/r", "--keep-checkout"}, false},
		{[]string{"o/r", "--measure"}, true},
		{[]string{"--measure", "o/r", "--plain"}, true},
	} {
		got, plain, err := scanArgs(tc.args)
		if err != nil || got[1] != "o/r" || slices.Contains(got, key) != tc.paid ||
			plain != slices.Contains(tc.args, "--plain") {
			t.Errorf("scan %v: args %v plain %t err %v", tc.args, got, plain, err)
		}
	}
	for _, args := range [][]string{
		{"--measure", "o/r", "--no-measure"}, {"o/r", "--no-verify", "--measure"},
		{"o/r", "extra", "--no-measure"}, {"--plain", "o/r", "--typo"},
		{"o/r", "--id", "--no-measure", "--measure"}, {"--plain"}, {"--commit", "abc"},
	} {
		if _, _, err := scanArgs(args); err == nil {
			t.Errorf("accepted %v", args)
		}
	}
}

func TestKeyValidationAndConfiguration(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", dir)
	if err := configure([]string{"set", "anthropic-key", dir}); err == nil {
		t.Fatal("accepted a directory")
	}
	if _, _, err := scanArgs([]string{"o/r", "--measure"}); err == nil {
		t.Fatal("accepted paid scan with no key")
	}
	key := filepath.Join(dir, "key")
	for _, spec := range []struct {
		data string
		mode os.FileMode
		ok   bool
	}{
		{" ", 0600, false}, {"offline", 0644, false}, {"offline", 0600, true},
	} {
		if err := os.WriteFile(key, []byte(spec.data), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(key, spec.mode); err != nil {
			t.Fatal(err)
		}
		err := configure([]string{"set", "anthropic-key", key})
		if (err == nil) != spec.ok {
			t.Errorf("mode %v: %v", spec.mode, err)
		}
	}
}

func TestDoctorRejectsOldPythonAndChecksClaudeLogin(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", dir)
	t.Setenv("PATH", dir)
	t.Setenv("HOPT_PYTHON", filepath.Join(dir, "python3"))
	for name, script := range map[string]string{
		"python3": "echo Python 3.9.6; [ \"$1\" = --version ]",
		"claude":  "if [ \"$1\" = auth ]; then echo '{\"loggedIn\":false}'; else echo installed; fi",
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n"+script+"\n"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	states := map[string]bool{}
	for _, c := range doctor(dir) {
		states[c.Name] = c.OK
	}
	if states["python"] || states["claude login"] || !states["claude CLI"] {
		t.Fatalf("unexpected checks: %v", states)
	}
}
