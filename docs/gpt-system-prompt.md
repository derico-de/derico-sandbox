# Codex-derived GPT system profile for Pi

Pi automatically appends `guest/gpt-system-prompt.md` before a GPT model starts
work. `guest/gpt-system-indicator.js` gates injection on the active model ID or
name, including provider-qualified IDs, custom deployments named GPT, and Codex
model IDs. Other model families keep their normal prompt. Switching models
updates the gate on the next user turn and clears the status for non-GPT models.

**Persistent mode is always active** in the shared GPT profile. Pi appends the
GPT-6.3 Astra persistence guidance on every GPT turn, including in print mode,
without a mode switch or a particular thinking level. The agent should follow
operations through completion, resume outstanding work after interruptions or
compaction, and take meaningful follow-up steps before finishing. User stop
requests, time limits, project rules and permission boundaries still apply.

The shared GPT profile gives the main agent standing permission to use parallel
subagents for independent checks, reviews and specialist tasks without asking
each time. If delegation is unavailable or restricted, the agent should do the
work directly. User opt-outs and permissions for the underlying actions still
apply.

This is a prompt-level setting. It preserves Pi's assembled prompt and tools
and leaves the selected model and API reasoning settings unchanged. It does
not add Codex's renewable 24-hour budget, background jobs or a runtime loop
that can restart a stopped turn.

The status is `GPT-SYSTEM: Codex profile` in interactive Pi. No banner is printed
to stdout, so print, JSON, and RPC modes remain usable. Reading a skill manually
is not required. A missing bundled prompt is an extension load error, rather
than silently claiming the profile is active.

## Host installation

From this repository:

```bash
./install-pi-gpt-system.sh
```

The installer uses `${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}` and replaces the old
`gpt-system-indicator.ts` hook. Existing dotfiles symlinks are preserved, and the
prompt is placed next to the resolved hook, with a link in the Pi extensions
directory when needed. Unrelated extensions and settings are untouched.
Run `/reload` in existing Pi sessions, or start a new session.

## Sandboxsh guests

The finalize stage bundles the hook and prompt under `/opt/sandboxsh/pi`.
Guest agent initialization installs them into Pi's extensions directory on every
boot, refreshing older shared credential state as well as project-local state.
The filenames replace the previous hook rather than installing a second one.
Both resources enter the finalize cache key and are included in wheels.
No network access is needed to load the profile.

For new images and VMs:

```bash
uv run sandboxsh image build
uv run sandboxsh recreate
```

An existing VM does not automatically receive new image contents. It needs a
recreate or an explicit installation of the hook and prompt. Reload any running
Pi session afterward; already-running sessions cannot discover new extensions
until reload.

## GPT auto-compaction

The hook provides `/gpt-compaction`. On the host, install the hook, run `/reload`,
then `/gpt-compaction` and `/reload` again. Sandbox agent initialization runs this
configuration command offline at boot for both shared and project-local state.

It enables Pi's global auto-compaction switch and writes native
`compaction.modelOverrides` for GPT models in Pi's registry, including custom
`models.json` entries. Each model gets
`reserveTokens = max(16384, contextWindow - 260000)`, so Pi compacts above 260,000
estimated context tokens. Small-context models compact earlier, retaining at
least Pi's default reserve. This does not reduce the model's advertised context
window or replace Pi's summarizer. Non-GPT overrides, ordinary token budgets,
recent-token retention, and unrelated settings are preserved.

Run the command again after adding models or changing their context sizes.
Project-level model overrides still take precedence. Pi's enable switch is
not model-specific: enabling it also enables automatic compaction for non-GPT
models, using their unchanged thresholds.

## Sources and refresh policy

Adapted from the `gpt-6.3-astra` entry in
[OpenAI's Codex model catalog at `6d81c1ff93`](https://github.com/openai/codex/blob/6d81c1ff938eb52a6984cbe0e7f5de7938a2c6c2/codex-rs/models-manager/models.json).
Under `model_messages`, compare `instructions_template`, `persistent_instructions`
and `persistent_turn_budget.instructions`. Always include the persistence
behavior when refreshing the profile, even if upstream makes it optional.
Keep Pi's own tool, permission and context handling.

OpenAI Codex is Apache-2.0 licensed. The local profile paraphrases and adapts its
working guidance. Refresh deliberately: compare the upstream instructions,
update the profile and source revision, run the tests, reinstall on the host,
and rebuild the guest image. Startup does not fetch changing upstream prompts.

## Tests

```bash
uv run --extra test pytest tests/test_pi_gpt_system.py tests/test_imagebuild.py
```

Tests load the actual hook in Node, check model gating, prompt preservation,
idempotence, model switching, and non-interactive output, and exercise host and
guest installation, including symlinks and shared state.
