Find the shell commands that check this repository: linters, type checks and tests.

Look at README, CLAUDE.md, CONTRIBUTING, Makefile, package.json scripts, pyproject.toml, tox.ini,
noxfile, and CI configuration (.github/workflows, .gitlab-ci.yml). Prefer the commands CI runs.

Rules:
- Each entry is one exact shell command, run from the repository root, without comments or explanations.
- Only commands that run offline and need no secrets.
- Leave out slow end-to-end or deployment steps.
- Do not run anything; only read files.
