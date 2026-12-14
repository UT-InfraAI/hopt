## Summary
Briefly describe the motivation and changes in this pull request.

## Checklist
- [ ] Python tests pass (`python3 -m pytest tests`)
- [ ] Go CLI checks pass (`cd cli && gofmt -l . && go vet ./... && go test ./...`)
- [ ] Web UI checks pass (`cd web && npm run typecheck && npm test && npm run build`)
- [ ] Added or updated regression tests for bug fixes or behavioral changes
- [ ] No secrets, run logs, or vendored third-party diffs committed
