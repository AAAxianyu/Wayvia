# Wayvia development

Read `docs/design.md`, `docs/development.md`, and `docs/development-goal.md` before changes. Preserve domestic direct routing, VPN-over-proxy order, server-only carrier secrets, and fail-closed protected traffic.

Work on `codex/` branches. Never change development-host routes, global firewalls, existing VPNs, or unspecified production servers. Network experiments run only in explicitly disposable Linux containers/VMs.

The GitHub repository is public. Never commit real host addresses, the upstream vendor's brand or binary names, device owner aliases, co-hosted service names, development-machine paths, or server backup paths; use the placeholders from `private/hosts.yaml` (`ENTRY_HOST`, `EXIT_HOST`, `NODE_IP_nn`, `PROVIDER_BRAND`, `U1`/`U2`, `cohost-a`, `<repo>`, `/root/<backup>`). `tests/unit/test_public_tree_is_redacted.py` enforces the structural part of this rule.

Run `make check`, `make demo`, `make test-configs`, and `make test-lab`. A missing experiment environment is a nonzero, explicit result. Record versions and evidence in `compatibility.yaml`, `docs/implementation-status.md`, and `docs/validation/`; distinguish software, isolated paths, and real deployment acceptance.

## Agent skills

### Issue tracker

Issues and specs live as Markdown files under `.scratch/<feature>/`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context: `CONTEXT.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
