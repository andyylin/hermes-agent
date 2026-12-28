# Andy Runtime Patch Queue

`andy-runtime` / live `runtime-deploy` is a deliberately small, linear patch
queue rebased on a frozen official tag. It is the only supported custom
runtime branch.

This file is the retained/retired **authority**, not a commit-count souvenir.
Score overlays as `KEEP` / `UPSTREAM-NOW` / `DROP` against the frozen tag
below. Do not score against newer untagged `main` or `rc.` / `abandoned-rc.`
tags. Do not replay `DROP` or `UPSTREAM-NOW` behavior on refresh.

Frozen upstream cutoff: `d8778557d325ba4ad5c7da02ec9717c7e7b72e66`
(`v1.1.2`). The annotated tag object is
`e143806669d1f8ae13c5d965afc4959afe017f7a`. Exact-SHA CI and review
evidence must name the peeled commit. This refresh is a `--no-ff` merge
of that peeled commit onto pre-merge `main`
`471da72ede5756126607d8a5b723a154219c7234`. `v1.1.1` is already an
ancestor (#101 was a merge commit), so no `-s ours` step was needed. Merge
this PR with a merge commit (not squash) so the next tag's merge base is
`v1.1.2`.
The previous cutoff was `4f19896848cf7d09d934ec99c12f1c2e6c7de6ec` (`v1.1.1`).
Scored against `v1.1.2` on 2026-12-28. Six files conflicted. KEEP overlays
stayed: `agent/subagents/background.py` keeps KEEP 7 routing keys and takes
v1.1.2 `private_to`; `terminal_backends/process_registry.py` keeps KEEP 7
`watcher_chat_type` and takes v1.1.2 `private_to`. Fork
`enabled_default_platforms` pruning stays in `gateway/status.py` with the
v1.1.2 live pid/argv stamp. `cron/AGENTS.md` keeps the fork `executions.db`
SQLITE_BUSY note and takes the v1.1.2 `pending_slot` drop rule.
`plugins/AGENTS.md` takes the v1.1.2 shim wording and keeps the fork v2.0.0
catalog-compat window. New Light release jobs take the fork free-runner
guard. PR #97 (`5c2c3ceace`) rpi5 frontend rebuild and dashboard runtime-SHA
pin stayed; those files are fork-only. The fork `hermes_state` stand-in
stays until v2.0.0. No KEEP item was upstreamed. No extra is removed.
`_config_version` stays 61. `web/` and `apps/desktop/` changed, so the rpi5
deploy rebuilds `hermes_cli/web_dist` and `apps/desktop/dist-webapp`.
`pyproject.toml` extras, `uv.lock` pins, and `pm/lock.json` are unchanged
apart from the fork declared version, so cutover stays the exceptional lane
because frontend assets changed. The fork's declared version is `1.1.2`.

v1.1.1 merge notes (kept for history): This refresh is a `--no-ff` merge
of that peeled commit onto pre-merge `main`
`770e86f201c577e75e5556f3a6931a8a091fe822`. `v1.1.0` is already an
ancestor (#98 was a merge commit), so no `-s ours` step was needed. Merge
this PR with a merge commit (not squash) so the next tag's merge base is
`v1.1.1`.
The previous cutoff was `064c0c9df2d1df27a813b5978bcd11fd757dcb2d` (`v1.1.0`).
Scored against `v1.1.1` on 2026-12-25. One file conflicted:
`.github/workflows/skills-index.yml` keeps the fork free-runner guard and
takes the v1.1.1 workflow body. KEEP overlays stayed. `tools/skill_manager_tool.py`
takes v1.1.1 `_edit_skill(..., skill_dir=)` and keeps KEEP 8 `new_skill=True`
Not-exclusion on create. PR #97 (`5c2c3ceace`) rpi5 frontend rebuild and
dashboard runtime-SHA pin stayed; those files are fork-only. The fork
`hermes_state` stand-in stays until v2.0.0. No KEEP item was upstreamed.
No extra is removed. `_config_version` stays 61. `web/` and `apps/desktop/`
changed, so the rpi5 deploy rebuilds `hermes_cli/web_dist` and
`apps/desktop/dist-webapp`. `pyproject.toml` extras and `uv.lock` pins are
unchanged; `pm/lock.json` bumps `cua-driver` 0.76.3 to 0.82.1, so cutover
is the exceptional lane. The fork's declared version is `1.1.1`.

v1.1.0 merge notes (kept for history): This refresh is a `--no-ff` merge
of that peeled commit onto pre-merge `main`
`1a7eba5ac8575d2843a740fcfae2beb0bf9d0e9b`. `v1.0.8` is already an
ancestor (#96 was a merge commit), so no `-s ours` step was needed. Merge
this PR with a merge commit (not squash) so the next tag's merge base is
`v1.1.0`.
The previous cutoff was `a6a705983d77be85fa50121eb5f7768f4f6c321d` (`v1.0.8`).
Scored against `v1.1.0` on 2026-12-24. Fourteen files conflicted. KEEP
overlays stayed: `gateway/outbound/send.py` and
`cron/scheduler_delivery_standalone.py` keep KEEP 2 email `subject`
metadata on the standalone sender, together with v1.1.0 `notify` /
`job_id` / Docker media pinning; `gateway/platforms/base.py` keeps KEEP 7
`own_line_tag_spans` MEDIA cleanup and takes v1.1.0 `turn_run_generation`.
`plugins/platforms/mattermost/adapter.py` did not conflict; KEEP 7
`delete_message` and `reply_to` stay. PR #97 (`5c2c3ceace`) rpi5 frontend
rebuild and dashboard runtime-SHA pin stayed; those files are fork-only.
The fork `hermes_state` stand-in stays until v2.0.0. No KEEP item was
upstreamed. No extra is removed. The tag adds the `_config_version` 61
migration, which drops a saved `voice.gpt_live.model: gpt-live-1.1` so
GPT-Live follows the credential default. `web/` and `apps/desktop/`
changed, so the rpi5 deploy rebuilds `hermes_cli/web_dist` and
`apps/desktop/dist-webapp`. `pyproject.toml` adds `quickjs-ng` and
`uv.lock` moves, so cutover is the exceptional lane and syncs deps. That
freeze set the fork version to 1.1.0.

v1.0.8 merge notes (kept for history): This refresh is a `--no-ff` merge
of that peeled commit onto pre-merge `main`
`4d1db62729dd8b7ee22f59f9ef1ae2119433adaf`. `v1.0.7` is already an
ancestor (#95 was a merge commit), so no `-s ours` step was needed. Merge
this PR with a merge commit (not squash) so the next tag's merge base is
`v1.0.8`.
The previous cutoff was `364f6582025d4c9c85690e1030924699f175b02d` (`v1.0.7`).
Scored against `v1.0.8` on 2026-12-21 (Joi Watch). Two files conflicted, both
resolved keeping both sides: `gateway/platforms/base.py` (KEEP 7 `reply_to`
threading on the per-image loop and `_send_image_batch` stays, together with
v1.0.8 `shown` / `link_fallback` accounting and the failed-batch notice) and
`plugins/platforms/mattermost/adapter.py` (KEEP 7 `reply_to` on the bundled
post and its fallback, and the fork `owed` list, which excludes refused remote
links exactly as upstream `retry` does, stay; v1.0.8 `linked` /
`link_fallback` accounting is carried). `tests/gateway/test_v108_reply_to_link_fallback.py`
guards both. `v1.0.8` turns `agent/shell_hooks.py` into the package
`agent/shell_hooks/` (still exports `register_from_config`) and moves
`agent/context_engine.py` to `agent/context_engine/contract.py` (the package
re-exports `ContextEngine`); neither breaks KEEP or local scripts/plugins.
No extra is removed. The tag adds the `_config_version` 60 migration, which
resets saved `lsp.enabled: true` / `lsp.install_strategy: auto` defaults;
Default config has no `lsp` section. Dependencies bump (certifi, pydantic,
slack-sdk, numpy and others), so the cutover syncs deps. That freeze set the
fork version to 1.0.8.

v1.0.7 merge notes (kept for history): This refresh is a `--no-ff` merge
of that peeled commit onto pre-merge `main`
`e8bb750cbd3c44ab045618bf9677601b6cce9ad1`. `v1.0.6` is already an
ancestor (#92 was a merge commit), so no `-s ours` step was needed. Merge
this PR with a merge commit (not squash) so the next tag's merge base is
`v1.0.7`.
The previous cutoff was `bfc3c81caa2837c53baa6930c3c9a458b1c0acc0` (`v1.0.6`).
Scored against `v1.0.7` on 2026-12-19 (Joi Watch). Three files conflicted, all
resolved preserving fork behavior: `hermes_cli/version_info.py` (upstream
rewrote the release lookup around `_merged_release`; the fork's declared-version
rule is re-applied on top, so the `0.0.0` placeholder is never a release and a
declared pyproject version newer than the newest merged semver tag still wins),
`tests/agent/prompt_cache_lifecycle/test_warmer_races.py` (upstream `_reaches`
already bounds the race-point wait at 60 s, covering the fork small-runner wait)
and `tests/gateway/test_journey_compress_restart_fifo.py` (upstream batches the
followers into one turn; the fork lean-tail assertion is kept on the batched
wire). PR #93 (Mattermost thread replies when `channel_id` is a post id) is not
in `v1.0.7`; `plugins/platforms/mattermost/adapter.py` and its tests are
byte-identical to pre-merge `main`. No KEEP file conflicted. `v1.0.7` removes
no files; the removed helper names are unreferenced by KEEP, the worktree and
local `~/.hermes/scripts`/`plugins`. The tag adds no `_config_version`
migration (59 before and after). `pyproject.toml` changes only the declared
version and a comment, `uv.lock` bumps `filelock` 4.2.6 to 4.3.2, and
`pm/lock.json` moves Node 26.12.1 to 26.15.1; no dependency or extra is added
or removed. That freeze set the fork version to 1.0.7.

v1.0.6 merge notes (kept for history): two files conflicted then,
`cron/scheduler_delivery.py` (KEEP 2 cron email subject metadata stays ahead of
the origin discriminators) and `gateway/platforms/base.py` (the fork's ordered
inline-MEDIA occurrence scan is kept; the fork inline-MEDIA step moved from the
removed `hand_back_unreadable_media` to `stage_docker_media`).

v1.0.4 merge notes (kept for history): one file conflicted then,
`.github/workflows/desktop-bundle-smoke.yml`; the NousResearch owner guard was
kept and re-applied to `install-e2e-windows-bundled.yml`. v1.0.4 removed
`gateway/pool_claim.py`, `hermes_cli/web_routers/pool_claim.py` and
`hermes_cli/shared_profile_warning.py`.

v1.0.0 upgrade notes that touch this host: legacy body-only
`X-Webhook-Signature` webhook deliveries are rejected with 401 (senders must
use `X-Webhook-Signature-V2` + `X-Webhook-Timestamp`); Feishu, Weixin, QQ Bot,
DingTalk, WeCom and Yuanbao left core as plugins; `hermes_state` / `SessionDB`
are a warn-once stand-in until v2.0.0; `/reload-mcp` and `/reload-skills` are
now `/reload mcp` and `/reload skills`; `dashboard.sessions` defaults to
`gateway`.

v1.0.0 rewrote `tools/mcp` (`lifecycle.py`, `server_run.py`, `common.py`
and more were deleted; shutdown now lives in `tools/mcp/runtime.py`, which
already reaps stdio process groups SIGTERM → 2 s → SIGKILL). The fork's
unlisted MCP stdio-shutdown overlay (`tools/mcp_tool_stdio_shutdown.py`,
`mcp.stdio_shutdown_grace_seconds`, the per-profile `reap_stdio` budget) was
dropped in this merge as UPSTREAM-NOW; it was never a ledger KEEP.
`tests/scripts/test_fork_overlay_imports.py` now fails when a guarded fork
file imports a first-party module or name the tag removed.

Upstream moved some files this merge touches: `tools/process_registry.py` is now
a generated shim over `terminal_backends/process_registry.py` (the
`watcher_chat_type` field of KEEP 7 is carried there), and the Bot Desktop
launcher lives in `bots/desktop/launcher.sh` (the `pick_xvnc` Xtigervnc
selection is carried there and in the leftover `tools/bot_desktop/launcher.sh`).

KEEP scorecard for this merge (v1.0.0 resolutions; items 1, 4, 5, 6, 7 and 8 merged cleanly, 2 and 3 were conflict-resolved preserving KEEP):

v1.0.0 notes: KEEP 2 keeps the cron email subject metadata ahead of the new upstream `session_id` route metadata in `cron/scheduler_delivery.py`; KEEP 3 keeps the fork `_write` retry path for `create_execution` in `cron/executions.py`. The fork-hosted-runner rewrite (bare `blacksmith-*` labels → `ubuntu-24.04` off NousResearch) was re-applied to every workflow.

v0.23.6 scorecard (kept for history):

1. LINE group collection — merged cleanly (allow, read-only archive, archive-and-dispatch, prefix-required).
2. Email notifications — conflict-resolved preserving KEEP. Multi-attachment sends still pass `metadata=` for subject and RFC threading. Cron standalone delivery still forwards `email_subject_template` / `email_thread_key`. Upstream `hash_for_log` on the log line is kept.
3. Cron delivery integrity — conflict-resolved preserving KEEP. In-flight standalone timeouts still set `standalone_in_flight` and are not queued for a second send. Session delivery and local-UI skips stay. Upstream room delivery and per-file media routing stay.
4. Bitwarden plaintext-cache purge — conflict-resolved preserving KEEP. `_purge_plaintext_disk_cache` still runs before validation, read, and fetch. The 429 retry and `key_prefix` / `strip_prefix` cache key stay. Upstream UUID / `server_url` validation and the `--` argv terminator coexist with those. v0.23.6 ships its own 429 retry and stale-cache fallback (`_fetch_with_rate_limit_retry`, 2 retries, honouring the "Try again in Ns" hint, plus status-field classification); that now replaces the fork retry loop (3 retries, jitter), so the 429 retry is UPSTREAM-NOW. The fork keeps `DEFAULT_BWS_CACHE_TTL_SECONDS` (600), `log_bws_calls`, `key_prefix` / `strip_prefix`, the purge, and the stale fallback helper. The fork 429 tests were re-pointed at the upstream retry count.
5. Memory Tree manual retrieval — merged cleanly. Core overlay files stay out of this tree; the user plugin remains the install path.
6. House runtime pin/refresh scripts — merged cleanly. `scripts/maintenance/refresh_andy_runtime.sh` and `pin-shared-hermes-runtime.sh` are unchanged by this resolution. Do not run the refresh script for this merge; it rebases onto floating upstream `main`.
7. Mattermost `delete_message` and CRT media — conflict-resolved preserving KEEP. `delete_message` stays. Batch image fallback still sends the chunk with `reply_to`. `is_bot` still includes `from_bot` and configured bot users (since v1.0.2 upstream verifies a `from_bot` hint against the sender account before marking it; raw prop trust is UPSTREAM-NOW and must not be replayed). Gateway batch images still take `reply_to`.
8. New-skill description Not exclusion — conflict-resolved preserving KEEP. `_validate_frontmatter(..., new_skill=True)` still requires a word-boundary `not` inside the index window and still rejects a new description over that budget (`system-prompt budget`). Upstream `_scan_baseline` runs after that check.

DROP and UPSTREAM-NOW items in this file were not replayed.

This tag declares Python 3.14 as the only supported runtime (`pyproject.toml`
marks every core dependency `python_version >= '3.14'`; `uv.lock` resolves
only for `>=3.14`). `hermes_bootstrap` calls
`hermes_cli.venv_sync.prepare_launch`. A stampless `.git` checkout at
`$HERMES_HOME/hermes-agent` is adopted by
`hermes_cli.post_update.step_adopt_blessed_checkout` with
`updateMechanism=self`, and the next launch can build a PM environment and
`execv` into the store Python. No KEEP file edits `hermes_bootstrap.py`,
`venv_sync.py`, or `post_update.py`. KEEP 6's pin script still
`ExecStart`s the shared venv via `python -m hermes_cli.main`, and that entry
imports `hermes_bootstrap`. `HERMES_DISABLE_LAZY_INSTALLS=1` makes
`prepare_launch` return before adoption and before `execv`. With no PM
install state, `pm.environments.activate_dependencies` then keeps a real venv
(`sys.prefix != sys.base_prefix`). The variable does not undo a stamp or a
committed PM generation written by an earlier unguarded launch.

Cron memory: take official `skip_memory=False` from this tag. Do not replay
`fc9cbc87` (skip MEMORY.md in scheduled jobs). Per-job toolset denylist still
wins.

Live topology fact: Default / Dad / Wife are **separate systemd gateways**,
not `gateway.multiplex_profiles`. Shared-process multiplexing stays retired.

## KEEP — missing or weaker upstream, and still used

1. **LINE group collection policy** — allowed, read-only, archived, and
   prefix-required groups. Read-only messages are archived before dispatch is
   stopped; archive groups can still dispatch; prefix-required groups strip an
   approved prefix before dispatch. Official LINE still has allowlists only.
2. **Email notifications** — standalone email sends multipart HTML plus plain
   fallback; cron jobs can use `email_subject_template` and `email_thread_key`
   for dated subjects and stable RFC threading. Inbound sessions isolate by
   RFC thread. `hermes send` exposes the same threading metadata. Official
   outbound is plain-text only.
3. **Cron delivery integrity** — pre-agent exits close / defer the session
   store; attachment fallback retries only confirmed failures; an already
   in-flight timeout is not retried because that could duplicate delivery.
4. **Bitwarden plaintext-cache purge** — encrypted-cache mode removes obsolete
   plaintext cache data fail-closed before validation, read, or fetch
   (`_purge_plaintext_disk_cache` from `fetch_bitwarden_secrets`,
   `BitwardenSource.fetch`, and `_write_encrypted_disk_cache`). The
   encrypted AES-GCM network-failure-only fallback is already upstream-owned.
   v0.21.6 removed the pre-decomposition `apply_bitwarden_secrets`
   PLUGIN-COMPAT shim; do not put that shim back.
5. **Memory Tree manual retrieval** — peeled to the user plugin at
   `plugin-export/memory-tree/` on branch `feat/memory-tree-user-plugin-20260905`.
   Copy to `~/.hermes/plugins/memory-tree` and enable via `plugins.enabled`.
   Core overlay files (`agent/memory_tree_*`, `hermes_cli/memory_tree.py`,
   `tools/memory_tree_tool.py`) are removed from this tree; keep
   `memory_tree.enabled: true` in config for Andy's runtime semantics once the
   plugin is installed.
6. **House runtime pin/refresh scripts** — `scripts/maintenance/refresh_andy_runtime.sh`
   and `scripts/maintenance/pin-shared-hermes-runtime.sh`. Ops, not product.
   They keep source SHA and the SQLite-safe interpreter separate.
7. **Mattermost `delete_message`** — official `cleanup_progress` only honors
   adapters that override `delete_message` (Telegram/Discord). Joi Mattermost
   posts thinking/tool bubbles, then deletes them after a successful final
   reply. Nemo PD One already has this; keep the DELETE + closed-session retry.
   Follow-ons still missing upstream, carried with this item:
   CRT typing sends `parent_id` (`_typing_parent_id_from_metadata`); a child
   agent or background process wakes the channel thread (`_ROUTING_KEYS` and
   `watcher_chat_type`); MEDIA images, voice, video, and documents stay in
   the CRT thread (`reply_to` on `_deliver_media_attachments` /
   `send_multiple_images`). Ephemeral progress was tried and then removed on
   this queue; interim progress stays persistent and returns post ids.
8. **New-skill description Not exclusion** — a newly created skill's
   description must contain a word-boundary `not` (any case) inside the
   skill-index window. The window is `SKILL_PROMPT_DESC_LIMIT` (60) in
   `agent/skill_utils.py`. `extract_skill_description` shows the full
   normalized description when it is at most that long, and only the first
   57 characters plus `...` when it is longer. New skills are already
   rejected past 60, so `_validate_frontmatter` (`new_skill=True` only)
   checks `normalized[:SKILL_PROMPT_DESC_LIMIT]`. `notes` and `knot` do not
   count. Edits and patches of existing skills are not checked. Official
   has no exclusion requirement.

## UPSTREAM-NOW — do not keep as a fork reason

Official already owns the equivalent or stronger contract:

- Encrypted Bitwarden outage fallback (not the plaintext purge above).
- Smart Discord auto-titling.
- Authz `_platform_gate_env` fail-closed on multiplex scoped allowlist misses
  (issue #72348).
- Telegram `_scoped_gate_env` and Signal scoped allowlist reads.
- Discord native thread rename via `edit(name=...)`.
- Dashboard password login behind `X-Forwarded-Prefix` (old fork commit
  `1dd23c9958`, never on GitHub). `hermes_cli/dashboard_auth/login_page.py`
  `render_login_html` / `_apply_proxy_prefix` sets `<main data-prefix>`, and
  `_PASSWORD_FORM_SCRIPT` posts to `prefix + '/auth/password-login'`.
  `hermes_cli/dashboard_auth/routes.py` `_prefix()` reads
  `prefix_from_request`, and `login_page` passes `prefix=_prefix(request)`
  into `render_login_html`. Do not re-add the fork patch.
- Mattermost DM top-level thread roots. Already in this tag via
  `5a0e0d35b9` (`fix(mattermost): preserve thread-local delivery hygiene`):
  `MattermostAdapter._last_post_failure_is_broken_thread_root`. Not a
  separate overlay.

## DROP — retired, reverted, or not load-bearing here

Do not revive:

- Discord free-response auto-threading overlay (Andy asked to drop 2026-09-07).
  Official: `skip_thread = no_thread OR is_free_channel`.
- Discord one-week thread retention / `discord.thread_auto_archive_minutes`
  (Andy asked to drop 2026-09-07). Official hardcodes 1440 minutes.
- Discord cron headings + `_markdown_tables_to_bullets` (Andy asked to drop
  2026-09-07). Official uses the shared `Cronjob Response` wrapper only.
- Shared-process profile multiplexing and the later isolate-policy stack
  (Discord mention/multiplex family, remaining gateway multiplex seams,
  LINE-as-multiplex-only scoping, cron `adapters_by_profile` fail-closed).
  Separate systemd units already isolate wife/dad/default.
- `Format cron deliveries per medium` and its immediate revert. Net zero.
  Do not replay this pair.
- Discord copy-fence isolation.
- Matrix additions.
- Projects / session-DB authority overlays.
- Buzz overlays.
- Custom Desktop bundles / desktop version lockstep as a product overlay.
- Custom no-live-FTS state policy.
- Obsolete Discord auto-title code.
- Cutoff-pin-only docs commits, contributor-email mapping hitchhikers,
  overlay CI contract churn, cold turn-lease test tweaks, and obsolete
  xfail retirement. Maintenance residue, not user-visible behavior.

## Two update lanes

Use the **routine lane** when the KEEP patch queue rebases cleanly and the
upstream delta does not change dependency manifests, database/schema behavior,
authentication, profile isolation, systemd topology, native/generated assets,
or other security-sensitive runtime contracts.

1. Run `scripts/maintenance/refresh_andy_runtime.sh --push` from a clean
   checkout.
2. Run focused tests/import probes for the upstream and KEEP overlay surfaces
   that actually changed. Broad GitHub CI is optional in this lane.
3. Fast-forward the canonical source checkout to the published runtime head.
4. Run `scripts/maintenance/pin-shared-hermes-runtime.sh --write` to refresh
   the exact source SHA in systemd without changing the SQLite-safe
   interpreter.
5. With separate just-in-time approval, activate Dad → Wife → Default, then
   Dashboard, verifying each before advancing.

On the rpi5 `main` checkout, a merge to `main` is that approval:
push-to-deploy (`docs/ops/README.md`) applies the merged SHA once every
gateway is idle, and rolls back on a failed health check. It never applies a
dependency-manifest change; that stays in the exceptional lane.

Use the **exceptional lane** when there is a rebase conflict or any dependency,
database/schema, authentication, profile-isolation, systemd/runtime,
native/generated-asset, security-sensitive, or broad core change. That lane
uses an isolated candidate, exact-SHA hosted CI, semantic review where it earns
its keep, rollback evidence, and the same staged activation order. Do not let
exceptional ceremony leak back into routine updates.

## Refresh procedure

From a clean `andy-runtime` checkout:

```bash
scripts/maintenance/refresh_andy_runtime.sh --push
```

The script fetches `upstream/main`, creates a timestamped backup branch, rebases
the KEEP patch queue, and publishes to Andy's fork only when `--push` is
requested. Rebase conflicts stop fail-closed with the backup intact and
automatically promote the work to the exceptional lane.

The normalized production topology keeps source and interpreter separate:
Default, Dad, Wife, and Dashboard import the canonical mutable checkout while
all four use the stable SQLite-safe interpreter. Default gateway and Dashboard
both open `/home/pi/.hermes/state.db`, so they must still use the same source
SHA and SQLite build. Prepare their next-start definitions with:

```bash
/home/pi/.hermes/scripts/pin-shared-hermes-runtime.sh --write
```

That writes one `92-canonical-runtime.conf` per service and archives obsolete
release/canary pins without recycling a process. Activate only after the lane's
checks pass, and never recycle a healthy profile without explicit approval.
