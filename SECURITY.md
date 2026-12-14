# Security Policy

## Threat Model & Operational Boundaries

HOpt orchestrates autonomous coding-agent CLIs (`claude`, `opencode`, `codex`), executes target-repository build/test/dependency commands inside Docker containers, and runs a local metering proxy (`hopt/meter.py`) for paid Anthropic API cache replay.

Before running HOpt on any target repository, keep these boundaries in mind:

1. **Untrusted Target Repositories:**
   - Dependency installation (`npm ci`, `pnpm install`, `uv sync`, `pip install -e .`) and harness test commands run inside Docker containers with the target repository bind-mounted at `/work`.
   - Agent CLIs run on the host with file tools and `docker exec` permissions (or inside Linux `bubblewrap` namespaces during `hopt.study`).
   - **Recommendation:** Only run live agents against repositories you trust, or run HOpt inside a dedicated disposable VM with rootless Docker.
2. **API Keys & Billing Safety:**
   - Store the paid-replay Anthropic API key in a `0600` file (e.g., `~/.config/hopt/anthropic.key`) passed via `--key-file` or `hopt config set anthropic-key`.
   - Do **not** export `ANTHROPIC_API_KEY` when running subscription-backed Claude Code sessions, as the CLI bills API usage instead of the subscription.
   - The metering proxy (`hopt/meter.py`) binds to loopback (`127.0.0.1`) or explicit container bridge peers and checks a per-session bearer token before forwarding requests up to the configured USD cap.
3. **Bubblewrap Isolation (`hopt.study`):**
   - `hopt/sandbox.py` masks sibling study arms, local credentials (`~/.config/hopt`, `~/.config/gh`), and HOpt documentation/knowledge inside mount/PID namespaces on Linux.
   - Bubblewrap does **not** restrict outbound network access or isolate a host-level Docker daemon for sessions with unrestricted shell access.

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately through GitHub's Private Vulnerability Reporting for this repository:
- https://github.com/UT-InfraAI/hopt/security/advisories/new

Include reproduction steps, affected files or commits, and potential impact. We will acknowledge reports within 5 business days and coordinate a fix before public disclosure.
