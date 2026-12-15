# Using Dotfleet

## Previewing changes

Run `check`, `diff`, `status`, `plan` and `deploy` in your dotfiles repository
or pass `--source PATH`.

Before committing, run `dotfleet check`. It reads files and modes from the
working tree, including untracked files Git doesn't ignore. It renders for both
macOS and Linux without contacting any account. Use `--explain` to review
paths, exclusions and where each file's strategy and mode come from.

The other commands inspect the selected accounts, defaulting to the local
account (`self`). **Source** means the selected commit rendered for the
account's operating system. **Installed** means what's on that account now.

| Command           | Question                                  |
| ----------------- | ----------------------------------------- |
| `dotfleet diff`   | What differs in content or permissions?   |
| `dotfleet plan`   | What would deployment do with my choices? |
| `dotfleet status` | Which accounts need attention?            |

A difference you kept appears in `diff` even when the plan is `clean`. Use
`diff --path PATH` to inspect one file and `status --explain` to see changes
since the last decision.

### Choosing a commit

`diff`, `plan`, `status` and `deploy` use `HEAD` by default. `plan` and
`deploy` reject tracked changes reported by Git and warn about untracked
files that would be deployed if committed. To skip these checks and pin
the source, pass the same commit ID to both commands with `--commit COMMIT`.

## Resolving conflicts

An existing file or a local edit can block deployment. If the plan offers no
choices, fix the reported problem first.

- `--keep-installed PATH[#/KEY]` chooses the installed value. A missing item
  stays missing.
- `--use-source PATH[#/KEY]` chooses the source value. If the source dropped
  the item, Dotfleet removes it.

A kept difference survives unrelated changes. If either value changes, you may
need to choose again. Use `--use-source` to resume following the source.

Preview choices with `plan` for one account at a time, even without a conflict.
You can repeat either option. When the plan is `applicable`, run `deploy` with
the same options.

Deployment reads the account again. Even with a pinned commit, `--use-source`
can overwrite edits made since the preview. Dotfleet makes no backups.

### Naming a file or key

- Use `PATH` relative to the home directory for a whole file, link or missing
  [merged document][shared]. A whole-file choice covers contents and
  permissions. Recreating a document restores only what the source declares.
- For a key, append `#/KEY` to the path. Separate nested keys with `/`. If an
  installed value hides nested keys, keep the parent or move the value aside
  before switching to the source. `--use-source` cannot discard unrelated keys
  when replacing a table with a single value.

Quote arguments for your shell. In keys, write `~0` for `~` and `~1` for `/`.
In filenames, double `#` and prefix a leading `-` with `./`.

## Removing files and keys

Delete or exclude a file and remove any rules that no longer match. To withdraw
one key from a merged document, omit it from the source.

On the next deployment, Dotfleet removes unchanged files and keys that followed
the source, including those that matched on first deployment. Kept differences
remain. A local edit can require another choice. Removing keys can leave empty
tables or documents.

Use `--keep-installed PATH` to stop managing a withdrawn path without changing
it. This also works if the entire document is withdrawn and can no longer be
parsed. To keep only specific keys, name each one.

### Changing how a path is managed

To change strategies or switch between a file and a link, use two commits.

1. Exclude the path and remove any rules that no longer match. Deploy on every
   account, keeping anything you want to preserve.
2. Remove the exclusion, configure the new strategy and preview before
   deploying. A whole-file preview can display the entire file.

## Accounts

Use only sources, controllers and accounts you trust. The controller reads
entire files, including unrelated keys.

List accounts in deployment order. With `--all`, `self` comes first, then
remotes alphabetically. A conflict blocks only the affected account.

### Remote accounts

Verify the host key and make sure SSH works without prompting. Run
`dotfleet target add DEST` to register the account. Supply `--name NAME` unless
`DEST` is a simple SSH alias. Use `--python PATH` for an absolute path to the
remote Python interpreter instead of `python3`.

An alias belongs to one controller. Each account has a stable UUID.

- `target list` shows saved routes. `target show TARGET` inspects an account.
- `target rename NAME NEW_NAME` and `target forget NAME` change only the
  controller's registry.
- Pass `--expect-identity UUID` to `target add` to verify an existing account.
  Use it with `plan` and `deploy` for a single remote to prevent an old command
  from following a reused alias to a different account.

### Account state

Dotfleet stores each account's ID and decisions in
`~/Library/Application Support/dotfleet/` on macOS or
`~/.local/state/dotfleet/` on Linux. Check inherited access control lists to
keep this directory private.

Move the directory with the account. Omit it when copying a home to another
account. Duplicate IDs can misdirect deployments.

## After an interruption

Dotfleet updates one file at a time without automatic rollback. A remote write
can continue after SSH disconnects. Wait for all writers to stop.

1. Inspect the affected account with `status --explain`, `diff` and `plan`
   using the original `--commit COMMIT`. Check the files even if status is
   `clean`.
2. Check for temporary state files and `.dotfleet-tmp-*` directories beside
   destinations. These leftovers can contain private data. Dotfleet won't
   remove them for you.
3. Retry with the same commit to avoid leaving newly installed files unmanaged.
   A choice to keep a value can survive a failed write. Omit choices for items
   Dotfleet has already stopped managing.

## Automation

Use `--format json` with `status`, `plan`, `deploy`, `target list` or
`target show`. Inspect each entry in `targets`. An `applicable` plan can update
decisions (`ownership_actions`) without changing files (`operations`).

| Command          | Exit `0`                    | Exit `2`             |
| ---------------- | --------------------------- | -------------------- |
| `check`          | Both systems render         | Rendering failed     |
| `diff`           | Compared, even if different | Comparison failed    |
| `status`, `plan` | Clean or applicable         | Blocked              |
| `deploy`         | Clean or applied            | Blocked or rejected  |
| `target show`    | Complete inventory          | Incomplete or failed |

A `rejected` deployment changed no managed files or choices. For `skipped`,
deployment never started on that account. If a result is `failed`,
`interrupted`, missing or incomplete, [inspect the account][retry] before
retrying.

Errors exit `1`. A failed deployment takes precedence over a blocked account. A
handled interruption takes precedence over both and exits `130` (SIGINT), `143`
(SIGTERM) or `129` (SIGHUP).

[retry]: #after-an-interruption
[shared]: configuration.md#merging
