---
title: "Autostart with systemd and README"
status: open
type: AFK
labels: [needs-triage]
blocked_by: [01-walking-skeleton]
---

# Autostart with systemd and README

## What to build

`tq install-service` writes a systemd user unit and prints the enable commands. The README explains installation, config, manual start and autostart (including WSL2).

## Acceptance criteria

- [ ] `tq install-service` writes `~/.config/systemd/user/tq.service` (path to `tq` resolved) and prints `systemctl --user enable --now tq` and `loginctl enable-linger`
- [ ] README covers `uv tool install .`, `tq init`, config, `tq serve`, autostart, WSL2 `systemd=true`

## Blocked by

- [01-walking-skeleton](01-walking-skeleton.md)
