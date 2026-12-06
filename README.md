# tq – Task Queue Service

Local service that moves ideas and tickets through plan → implement → review → merge with Claude Code agents.
See `CONCEPT.md` (behaviour), `SPEC.md` (contracts) and `issues/` (implementation slices).

## Development

```bash
uv sync                               # install
uv run playwright install chromium    # once, for e2e tests
uv run pytest                         # unit, integration, e2e
node --test 'tests/js/*.test.js'      # dashboard unit tests
uv run tq init && uv run tq serve     # run locally: http://127.0.0.1:7878
```
