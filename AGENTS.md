# agent rules

- when we are talking here about sandboxes, we mean the sandboxes created and managed by this repo "sandboxsh"

## Shell commands — all agents, including Claude Code

- Write simple, flat Bash commands with one clear operation per command. Split complex work into separate commands instead of deeply nested shells, substitutions, or quoting.
- Prefer explicit paths and literal arguments. Never use unvalidated or unquoted variable expansions; validate any necessary variable before use, especially paths used for deletion or overwriting.
- Keep shell control variables such as `HOME`, `PATH`, and `TMPDIR` unchanged; use task-specific variable names instead.
- For `rm -rf`, first verify the intended target and change into its parent directory. Only after `cd` succeeds, delete a single quoted basename with `rm -rf -- 'name-of-the-file-or-folder'`; never pass a path.
- Before every `rm -rf`, explicitly check that the target name is nonempty, is neither `.` nor `..`, and contains neither `/` nor `*`. Abort deletion if any check fails; never use globs or unchecked variables as deletion targets.
- commit your changes after the work is done

