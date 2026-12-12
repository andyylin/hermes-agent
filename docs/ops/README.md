# rpi5 operations

Runbooks and tooling for the Raspberry Pi 5 host (`rpi5` on the tailnet). The
host's runtime changes only through merged repo code.

- [`rpi5-vanilla-migration.md`](rpi5-vanilla-migration.md): the one-gateway
  vanilla cutover (`rpi5-vanilla-migration.sh`, `rpi5_migration.py`).
- [`schema52_sibling_recovery.md`](schema52_sibling_recovery.md): sibling
  profiles already stamped schema 52 while the code is still v0.22.5.
- Push-to-deploy, below (`rpi5_deploy.py`, `rpi5_deploy_engine.py`,
  `rpi5_deploy_probe.py`, `systemd/`, `.github/workflows/rpi5-deploy.yml`).

## Push-to-deploy

A merge to `main` reaches the Pi in seconds. A restart waits until every
gateway is idle.

1. `.github/workflows/rpi5-deploy.yml` runs on each push to `main`. It joins
   the tailnet as an ephemeral `tag:ci` node, then POSTs
   `{repository, ref, sha}` to `https://rpi5.<tailnet>.ts.net:8443/deploy`.
   The body is signed with HMAC-SHA256 over `<timestamp>.<body>`.
2. `tailscale serve` on the Pi terminates TLS and proxies to
   `hermes-deploy.service` on `127.0.0.1:9180`. The listener rejects a missing
   or bad signature, or a timestamp more than 300 s off, with 401. It rejects
   another repository or ref with 403. A SHA that is already deployed, older
   than deployed or pending, or rolled back before is a no-op (200) or 409, so
   a replayed request cannot downgrade the host. Otherwise it answers 202 and
   queues the SHA. The newest queued SHA wins.
3. The worker fetches `origin/main` and requires the SHA to be on it and to
   fast-forward from the deployed SHA. It also requires the live checkout to
   be clean, on `main`, and at the deployed SHA. Then it classifies
   `git diff --name-only deployed..target`:

   | Diff touches | What happens |
   |---|---|
   | only `docs/`, `website/`, `tests/`, `.github/`, root `*.md` (not `SOUL.md`), `AGENTS.md` | fast-forward, re-stamp, restart follower units, no gateway restart |
   | `skills/`, `optional-skills/` (plus the above) | fast-forward, re-stamp, `sync_skills`, restart follower units, no gateway restart |
   | anything else | staged release, idle gate, restart, health check, rollback |
   | `pyproject.toml`, `uv.lock`, `setup.py`, `pm/lock.json` | not applied; `needs_manual` (the exceptional lane in `ANDY_RUNTIME_PATCHES.md`) |

   The skills path works because the skills prompt cache keys on the skill
   files' manifest (`agent/prompt_builder.py`, #92313). New sessions see the
   new skills, and open sessions keep their cached prompt.
4. Restart path:
   - **Release dir.** `git worktree add --detach <home>/deploy/releases/<sha>`.
     Under the committed PM interpreter, with a scratch `HERMES_HOME`, every
     changed `.py` is compiled and the gateway's entry modules are imported
     from that tree. A failure stops here, before anything is stopped. The
     live tree stays at `~/.hermes/hermes-agent`, because
     `pm.environments.install_key` hashes the resolved checkout path. The
     swap is a fast-forward of that checkout, not a symlink. The current and
     previous release worktrees are kept.
   - **Preflight.** Still before anything is drained or stopped, the deploy runs
     `~/.hermes/hermes-agent/.hermes/bin/hermes --run-module docs.ops.rpi5_deploy_probe
     --checkout ~/.hermes/hermes-agent preflight --home <each profile home>`.
     Going through the launcher gives the probe the interpreter and PM
     environment a restarted gateway gets. It imports aiohttp, httpx2 and mcp,
     then resolves each home's Bitwarden secrets through `apply_all`, the same
     call gateway startup makes (fresh cache, live `bws`, then the stale encrypted cache on a
     transport failure). It prints counts and error kinds, never values. A
     failure, such as a BWS `429 Too Many Requests`, ends the deploy with every
     unit still running. Run the same command by hand before a manual restart.
   - **Idle gate.** `rpi5_deploy_probe.py idle` reads each home's
     `gateway_state.json` through `gateway.status` (PID-reuse guard, heartbeat
     staleness). A live gateway counts as idle only when it is `running` or
     `degraded`, its heartbeat is fresh, and `active_agents` is 0.
     `active_agents` already sums chat turns, cron jobs, API runs, and
     deferred workers (`GatewayRunner._active_work_count`). That has to hold
     for 20 s, and only for a managed gateway unit. A standalone gateway is
     not waited on and does not receive the drain marker. Then the deploy
     writes the official drain marker
     (`gateway.drain_control.write_drain_request`, `suppress_notification`),
     so new turns are refused and no "shutting down" broadcast goes out. If a
     turn slipped in, the deploy waits up to 120 s for it, then clears the
     marker and goes back to waiting. Nothing is ever interrupted, and there
     is no overall timeout.
   - **Swap.** Stop the configured units and wait until each is `inactive` or
     `failed` before the checkout moves. The wait is `stop_timeout_seconds`
     when that is set, otherwise the unit's `TimeoutStopSec`
     (`systemctl show -p TimeoutStopUSec`) plus 15 s, and never less than
     45 s. A missing, zero, or infinite unit limit uses 45 s. Set the
     explicit budget in `config.json`, with `serve --stop-timeout SECONDS`,
     or with `RPI5_DEPLOY_STOP_TIMEOUT` when the config key is absent
     (flag, then config, then env). The listener used to treat a
     `systemctl stop` that returned in about 7 s as a failed stop and start
     the units again. The multiplexed gateway takes about 17 s to shut down,
     so that path restarted the old checkout and logged it like any other
     result. If a unit is still not inactive when the budget runs out, the
     deploy aborts: the checkout is not moved, the units are not started (a
     start queued behind the stop would boot the old tree), and
     `state.json` records `last_result.outcome` `aborted`. That is not
     `deployed`. The listener logs it at error, and the drift check reports
     it. The SHA is not added to `failed_shas`, so a later notify can retry.
     Then clear the marker, fast-forward,
     re-stamp with `write_source_stamp` (as `hermes update` does), and migrate
     only the deploy target (`stamp --home` of that one profile, after
     `config.yaml` is copied aside). Sibling profiles are not opened. Then
     start. A non-zero exit from that stamp, including 24, rolls the checkout
     back; the rollback stamp itself does not migrate, so a tree from the
     previous release can still answer it.
     A gateway drop-in (for example `97-restart-webui.conf`) may restart
     `hermes-webui.service` with the gateway; the deployer skips a second
     follower restart when that unit already came up with the gateway.
   - **Follower units (noop/hot).** After the checkout moves and
     `state.json` is updated, the worker immediately `systemctl restart`s
     each configured follower and checks `is-active` (no idle gate; that
     applies only to gateway restarts). A follower whose `is-enabled` state
     is `masked`, `masked-runtime`, `disabled`, or `not-found` is skipped
     instead of restarted. A failed follower restart is logged
     and recorded in `state.json` but does not roll back the checkout. The
     hermes-webui process imports `run_agent` in-process and records git HEAD
     at boot; it must restart whenever HEAD changes without a gateway restart.
   - **Health, 120 s.** Required units (the configured gateway units) must be
     `is-active`. A follower whose `systemctl is-enabled` state is `masked`,
     `masked-runtime`, `disabled`, or `not-found` is not required: it is
     logged as skipped and does not fail the check or trigger a rollback.
     `GET /health` must return `status: ok`. Only the managed gateway units
     count: each must be `running` with `code_sha == target`. A degraded
     required gateway fails this check. A standalone gateway is ignored — one
     started with `--idle-exit`, or any live gateway whose pid is not the
     MainPID of a required gateway unit. The log line records pid, profile
     and reason, and the deploy leaves that process running. A failure of a
     required unit, `/health`, or a managed gateway runs the idle gate again
     and resets to the previous SHA.
     The same check runs after that reset. If the reset did not move the
     checkout, the recorded outcome says so and does not claim the previous
     SHA was restored. The same rollback runs for every other non-zero exit
     after the checkout has moved, including exit 24. The failed SHA is
     refused from then on.
5. **Self-update.** When a deploy changes the deployer's own files, the
   listener runs `self-test` from the new copy, then exits so systemd starts
   it. A changed `docs/ops/systemd/*.in` sets `reinstall_needed`. The drift
   check reports that until you re-run the installer.

The drift check (`hermes-deploy-drift.timer`, every 15 minutes) exits 1 and
logs `drift: ...` to the journal when any of these is true:

- the live checkout is not at the deployed SHA, or has modified or untracked
  files (paths only);
- a managed gateway's `code_sha` is not the last restarted SHA (standalone
  and `--idle-exit` gateways are ignored);
- a deployed diff still needs a restart;
- the last deploy rolled back, aborted, failed, or needs manual work;
- a follower unit failed to restart on the last deploy;
- `origin/main` is ahead with nothing pending (a missed notify).

Before reporting, the drift job immediately restarts any follower whose
`ActiveEnterTimestamp` is earlier than the deployed commit time (covers a
manual `git pull` on the checkout while the tree still matches
`deployed_sha`). That remediation does not wait for gateway idle either.

The last report is in `~/.hermes/deploy/drift.json`. Check with
`systemctl status hermes-deploy-drift.service` or `systemctl --failed`.

State lives in `~/.hermes/deploy/`: `config.json`, `hmac.key` (0600),
`state.json`, `releases/`. To see where a deploy is, run
`python3 ~/.hermes/hermes-agent/docs/ops/rpi5_deploy.py status --home ~/.hermes`
or `journalctl -u hermes-deploy -f`. To retry a failed notify, re-run the
workflow job.

If a deploy recorded `rollback_failed` only because a masked or disabled
follower was treated as required, and that SHA is already what `HEAD` and the
gateways are running, record it without restarting or moving anything. Dry-run
first; it prints the `state.json` change and writes nothing. The real command
refuses unless `HEAD` is that SHA, the required units are active, and every
managed gateway is `running` at that `code_sha`. Standalone gateways are
ignored on the same rule as health. It then sets `deployed_sha` and
`runtime_sha`, removes that SHA from `failed_shas`, and clears a `last_result`
that names it. With Default and group-assistant already on `3c39969b` and a
standalone `utility-agent` left running:

```bash
python3 ~/.hermes/hermes-agent/docs/ops/rpi5_deploy.py record-deployed \
  --home ~/.hermes --sha 3c39969b3e4c002f9742a5027ea896c94050e44c --dry-run
python3 ~/.hermes/hermes-agent/docs/ops/rpi5_deploy.py record-deployed \
  --home ~/.hermes --sha 3c39969b3e4c002f9742a5027ea896c94050e44c
```

### One-time setup (Andy)

1. **Tailscale OAuth client.** In the admin console, go to Settings → OAuth
   clients → Generate. Use scope `auth_keys` (write) and tag `tag:ci`. Runner
   nodes are ephemeral and pre-authorized. (Instead, the action's `audience`
   input with Tailscale workload identity federation avoids a stored secret;
   swap `oauth-secret` for `audience` and add `id-token: write`.)
2. **Tailscale ACL.** Let `tag:ci` reach only the deploy port on the Pi. The
   Pi does not need to be tagged:

   ```jsonc
   "tagOwners": { "tag:ci": ["autogroup:admin"] },
   "hosts":     { "rpi5": "100.x.y.z" },
   "grants": [
     { "src": ["tag:ci"], "dst": ["rpi5"], "ip": ["tcp:8443"] }
   ]
   ```

   With legacy `acls`, use
   `{"action": "accept", "src": ["tag:ci"], "dst": ["rpi5:8443"]}`. Leave
   `tag:ci` out of every other rule. MagicDNS and HTTPS certificates must be
   on for `tailscale serve --https`.
3. **Install on the Pi.** Do this from the deployment checkout, at a revision
   that contains this tooling. Run it once, and again whenever
   `docs/ops/systemd/` changes:

   ```bash
   cd ~/.hermes/hermes-agent
   docs/ops/rpi5-vanilla-migration.sh --install-deploy-listener
   ```

   This creates `~/.hermes/deploy/` with a new `hmac.key`, a `config.json`,
   and `state.json` recording the current HEAD as deployed. It never
   overwrites them. It installs `hermes-deploy.service`,
   `hermes-deploy-drift.{service,timer}`, and
   `/etc/sudoers.d/hermes-deploy`, which allows `systemctl stop`/`start` of
   the configured system units and nothing else (validated with
   `visudo -cf`). Then it runs
   `tailscale serve --bg --https=8443 http://127.0.0.1:9180`. It refuses
   while a deploy is in flight.
4. **Check `~/.hermes/deploy/config.json`.** The defaults restart
   `hermes-gateway.service` (system) and check
   `http://127.0.0.1:8642/health`. **Follower units** restart on any
   checkout HEAD change when the gateway did not restart (noop/hot deploys),
   and are remediated by the drift timer when they booted before the
   deployed commit. If `follower_units` is omitted, the deployer uses
   `hermes-webui.service` when that unit is installed; set
   `"follower_units": []` to disable. Each entry matches `units` (for
   example `{"name": "hermes-webui.service", "scope": "system"}`). Use
   `"scope": "user"` for a `systemctl --user` unit. Set `health_url` to the
   API server's bind address if it does not listen on loopback. Re-run step
   3 after you add a system follower, so `restart` is allowed in sudoers.
   Other keys: `idle_settle_seconds`, `drain_confirm_seconds`,
   `health_timeout_seconds`, `stop_timeout_seconds`, `port`, `https_port`.
   `stop_timeout_seconds` is how long a restart deploy waits for each unit
   to become inactive (see Swap above). Leave it unset to use
   `TimeoutStopSec` plus 15 s, with a 45 s floor.
5. **Repository secrets and variable** (Settings → Secrets and variables →
   Actions):

   | Name | Kind | Value |
   |---|---|---|
   | `TS_OAUTH_CLIENT_ID` | secret | OAuth client id from step 1 |
   | `TS_OAUTH_SECRET` | secret | OAuth client secret from step 1 |
   | `RPI5_DEPLOY_HMAC_KEY` | secret | contents of `~/.hermes/deploy/hmac.key` |
   | `RPI5_DEPLOY_URL` | variable | `https://rpi5.<tailnet>.ts.net:8443/deploy` |

   To set the key without printing it, from a machine with `gh`:

   ```bash
   ssh pi@rpi5 cat .hermes/deploy/hmac.key | gh secret set RPI5_DEPLOY_HMAC_KEY -R andyylin/hermes-agent
   ```

6. **Verify.** Run the `rpi5 deploy` workflow by hand (workflow_dispatch). It
   should print `200 {"result": "already deployed", ...}`. Then
   `systemctl start hermes-deploy-drift.service` should exit 0.

To rotate the key, delete `~/.hermes/deploy/hmac.key`, re-run step 3, and
update the secret.

### Not covered

- `config.yaml`, `.env`, `SOUL.md` and memories live in the profile homes,
  not in this repo, so a deploy never edits them. Prompt text is Python
  (`agent/prompt_builder.py`) and goes through the restart path. Reloading
  config without a restart would need gateway support that does not exist
  today.
- A dependency change (`pyproject.toml`, `uv.lock`, `setup.py`, `pm/lock.json`) is left
  for the exceptional lane: `hermes pm install` plus a staged activation.
  The next push after that deploys normally.
- The web dashboard bundle (`hermes_cli/web_dist`) is gitignored, and
  `hermes dashboard` rebuilds it on launch. The rpi5 WebUI is the separate
  hermex app.
