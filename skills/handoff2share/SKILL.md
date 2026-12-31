---
name: handoff2share
description: Run handoff and save the document in this sandbox's shared-assets folder.
argument-hint: "What will the next session be used for?"
disable-model-invocation: true
---

# Share a handoff

For example, `/skill:handoff2share finish the migration` in Pi prepares the next session to finish the migration.

## 1. Find the share

```bash
findmnt -rno TARGET,VFS-OPTIONS -R -M /shared-assets
```

`/shared-assets` is the read-only view of all sandboxes. This sandbox owns the **one** `rw` mount directly below it, for example `/shared-assets/gh-buddy`. Use its basename as the sandbox name. Check that the target is an existing, writable directory.

If the mount is missing, ambiguous or unwritable, **warn and stop** before running `handoff`. For example:

> Warning: I couldn't identify a writable shared-assets folder for this sandbox. No handoff was written. Check the `/shared-assets` mounts in `.sandboxsh.json` on the host.

Never create a missing share, guess from the working directory or fall back to a local file.

## 2. Write the handoff

Read the installed `handoff` skill's `SKILL.md` in full and follow it with the user's arguments as the next session's focus. It is user-invoked, so read it directly from `~/.agents/skills/handoff/SKILL.md` or the sibling `../handoff/SKILL.md` relative to this skill. If unavailable, warn and stop.

Override its temporary directory with `<share>/handoff-<YYYY-MM-DD-HHMMSS>-<topic>.md`. Use a short, non-sensitive slug and a fresh filename. Preserve existing files and symlinks.

Identify the source sandbox and, when available, the branch and commit. Every sandbox with the mount can read this file. Apply `handoff`'s redaction rules, flag references that only exist locally and share only the Markdown document.

Verify the file was saved, then give its full path and the command to load it, for example `/skill:load-shared-asset gh-buddy` in Pi or `/load-shared-asset gh-buddy` in Claude Code.
