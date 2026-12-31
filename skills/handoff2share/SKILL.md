---
name: handoff2share
description: Run handoff and save the document in this sandbox's shared-assets folder.
argument-hint: "What will the next session be used for?"
disable-model-invocation: true
---

# Share a handoff

For example, `/skill:handoff2share finish the migration` in Pi prepares the next session to finish the migration.

## Critical rule: the handoff must be self-contained

The receiving sandbox has **no access** to this sandbox. It cannot read this
sandbox's files, reach its VMs, run `incus`, or resolve any host paths. Every
piece of information the next session needs must be **embedded directly in the
Markdown document**:

- **Embed patches inline** as diff blocks, not as file paths.
- **Embed file contents** when the next session needs to write or compare them.
- **Embed commands** with their full text, not references to scripts on disk.
- **Never reference** local paths (`/home/...`, `/workspaces/...`), VM names,
  `incus` commands, host-only tools, or any resource that only exists here.
- If something cannot be embedded (too large, sensitive), say so explicitly
  and describe what the user must provide manually.

A handoff that says "apply the patch at /some/local/path" is broken. A handoff
that includes the patch content in a code block works everywhere.

## 1. Find the share

```bash
findmnt -rno TARGET,VFS-OPTIONS -R -M /shared-assets
```

`/shared-assets` is the read-only view of all sandboxes. This sandbox owns the **one** `rw` mount directly below it, for example `/shared-assets/gh-buddy`. Use its basename as the sandbox name. Check that the target is an existing, writable directory.

If the mount is missing, ambiguous or unwritable, **warn and stop** before running `handoff`. For example:

> Warning: I couldn't identify a writable shared-assets folder for this sandbox. No handoff was written. Check the `/shared-assets` mounts in `.sandboxsh.json` on the host.

Never create a missing share, guess from the working directory or fall back to a local file.

If `/shared-assets` is not mounted but the sandbox can reach another sandbox's
VM that has it mounted read-write (e.g. via `incus exec`), writing through
that VM is acceptable. Verify the file appears at the expected host path
afterwards.

## 2. Write the handoff

Read the installed `handoff` skill's `SKILL.md` in full and follow it with the user's arguments as the next session's focus. It is user-invoked, so read it directly from `~/.agents/skills/handoff/SKILL.md` or the sibling `../handoff/SKILL.md` relative to this skill. If unavailable, warn and stop.

Override its temporary directory with `<share>/handoff-<YYYY-MM-DD-HHMMSS>-<topic>.md`. Use a short, non-sensitive slug and a fresh filename. Preserve existing files and symlinks.

Identify the source sandbox and, when available, the branch and commit. Apply `handoff`'s redaction rules.

**Before saving, review the document for self-containment:**

- Remove or inline every reference to local file paths.
- Replace "apply the patch at X" with the actual patch content in a diff block.
- Replace "run the script at X" with the actual commands.
- Replace "see the file at X" with the relevant excerpt inline.
- If the next session needs to write a file, include its full intended content.

Verify the file was saved, then give its full path and the command to load it, for example `/skill:load-shared-asset gh-buddy` in Pi or `/load-shared-asset gh-buddy` in Claude Code.
