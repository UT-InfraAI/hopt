package backend

import (
	"os"
	"path/filepath"
	"testing"
)

func TestRootPrefersHOPTHOMEOverCwd(t *testing.T) {
	realRoot := t.TempDir()
	fakeCwd := t.TempDir()
	for _, d := range []string{realRoot, fakeCwd} {
		if err := os.MkdirAll(filepath.Join(d, "hopt"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(d, "hopt", "sweep.py"), []byte("# stub\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("HOPT_HOME", realRoot)
	orig, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chdir(orig) })
	if err := os.Chdir(fakeCwd); err != nil {
		t.Fatal(err)
	}
	got, err := Root()
	if err != nil {
		t.Fatalf("Root() error: %v", err)
	}
	if got != realRoot {
		t.Errorf("Root() = %q, want %q", got, realRoot)
	}
}

func TestPythonRespectsEnv(t *testing.T) {
	t.Setenv("HOPT_PYTHON", "/custom/python3")
	if got := Python(); got != "/custom/python3" {
		t.Errorf("Python() = %q, want /custom/python3", got)
	}
	t.Setenv("HOPT_PYTHON", "")
	if got := Python(); got != "python3" {
		t.Errorf("Python() = %q, want python3", got)
	}
}
