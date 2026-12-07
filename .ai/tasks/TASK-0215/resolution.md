# Spec Change Resolution (`TASK-0215`)

## Context

`REV-0010` (`REQUEST_CHANGES`) confirmed `RF-004`, `RF-016`, `RF-018`, and `RF-019` are resolved and raised six findings:
- **Python stdlib / POSIX syscall boundary (`RF-002`, `RF-013`, `RF-014`, `RF-005`)**:
  - POSIX / Python stdlib has no `mkdir_and_open`, `unlink_if_inode`, or `frmdir(fd)` syscall, nor an atomic `CALL+STORE_FAST` bytecode.
  - `src/aiflow/codex_permissions.py` already pins parent/staging/destination directory descriptors (`O_NOFOLLOW | O_DIRECTORY`, `0o700`), checks `fstat` ownership (`st_uid == os.geteuid()`), checks emptiness (`os.listdir(dst_fd) == []`) and `(st_dev, st_ino)` identity immediately before `os.unlink(..., dir_fd=...)` and `os.rmdir(..., dir_fd=...)`, and avoids touching pre-existing directories when `claim_returned` is `False`.
- **Actionable defects (`RF-020`, `RF-021`)**:
  - `RF-020`: Track `rules_dir_created` before `os.open("rules", ...)` so failure before `rules_dir_id` assignment still removes staging `"rules"` via `os.rmdir("rules", dir_fd=stage_fd)`.
  - `RF-021`: Update `fd-pre-id-fail` in `tests/unit/test_codex_permissions.py` so `os.rmdir` fails only for `"fd-pre-id-fail"` (not staging dirs), proving destination `rmdir` diagnostics reach the caller.

## Resolution

1. Update `.ai/tasks/TASK-0215/spec.md` item 4 (and non-goals / acceptance criterion 3) to explicitly state the process-level threat model assumptions: Python stdlib `os.mkdir` + `dir_fd` (`0o700`, `O_NOFOLLOW`, `O_DIRECTORY`, `geteuid`, `listdir == []`, `(st_dev, st_ino)` checks) protects against accidental collisions, symlinks/reparse points, and stale identity mismatches, while assuming no adversarial same-UID directory/file replacement in adjacent-syscall windows (`mkdir -> open`, `stat -> unlink/rmdir`) and no asynchronous `KeyboardInterrupt` in the single-bytecode return window between `os.mkdir` returning and storing `claim_returned` / `stage_created` (alongside the already-excluded `SIGKILL`).
2. Implement `RF-020` and `RF-021`, re-verify with full `V1` (`aiflow verify TASK-0215`), and complete independent cross-family design & implementation reviews.
