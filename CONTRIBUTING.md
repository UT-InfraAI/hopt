# Contributing to HOpt

Thank you for your interest in contributing to HOpt!

## Development Setup

Requirements:
- Python 3.12+ (runtime uses stdlib only; `pytest` for tests)
- Go 1.26.5+ (for `cli/`)
- Latest Node.js 22.x (at least 22.22.2) and `npm` (for `web/`)
- Git (and Docker if running container-backed integration rehearsals)

Start with the [offline example](examples/README.md) and [code map](docs/architecture.md). To propose a new cache optimization rule, see [Writing rules](docs/writing-rules.md).

## Running Tests

All three components have fast offline test suites that make no paid API calls:

```sh
# Verify the offline walkthrough and run the Python test suite
python3 -I -B examples/quickstart.py
python3 -m pytest tests

# Go CLI formatting, vet, and tests
(cd cli && test -z "$(gofmt -l .)" && go vet ./... && go test ./...)

# Web UI typecheck, unit tests, and production build
(cd web && npm ci && npm run typecheck && npm test && npm run build)
```

To explore the web UI locally with synthetic data and zero API cost:

```sh
(cd web && npm ci && npm run dev)
# Open http://localhost:5173/?demo or http://localhost:5173/runs?demo
```

## Guidelines

- **Keep `hopt/` stdlib-only:** Do not add third-party runtime dependencies to the Python pipeline.
- **No vendored third-party diffs or datasets:** Do not commit upstream `fix.diff` files or external corpora into `knowledge/`. Reference upstream PRs/commits via `meta.json` URLs (`python3 -m hopt.knowledge fetch-diffs` downloads them on demand).
- **Never commit secrets or run artifacts:** Keep API keys, `runs/`, and `work/` outside git.
- **Add regression tests:** Bug fixes in verification, metering, sandbox isolation, or CLI routing should include an offline unit test in `tests/`, `cli/`, or `web/`.

## Pull Request Process

1. Fork the repository and create a topic branch from `main`.
2. Ensure Python, Go, and Web checks pass locally.
3. Open a pull request describing the motivation, changes, and verification steps.

## License

By contributing to HOpt, you agree that your contributions will be licensed under the Apache License, Version 2.0 (see [LICENSE](LICENSE)).
