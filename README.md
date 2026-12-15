# Dotfleet

Deploy version-controlled dotfiles to your local user account or to other
accounts over SSH. Install whole files, render templates for macOS and Linux or
merge values by key while preserving the rest of a document.

## Requirements

Use macOS or Linux on ARM64 or x86-64.

- The machine running Dotfleet (the **controller**) needs Git and Python 3.14
  or newer. For remote accounts, it also needs OpenSSH.
- Each remote account needs SSH access, `/bin/sh` and Python 3.12 or newer.

## Install

Install with [uv](https://docs.astral.sh/uv/) on the controller.

```sh
uv tool install dotfleet
dotfleet --version
```

## Getting started

Keep your dotfiles repository outside the paths you plan to manage. Create
`.dotfleet/source.toml` at its root.

```toml
schema_version = 1
source_id = "dotfiles"
```

By default, Dotfleet installs each committed file outside `.dotfleet/` in full
at the same path under your home directory. Use the [manifest][configuration]
to exclude repository-only files, set permissions or merge documents by key.

1. In the repository, run `dotfleet check --explain` to review the
   destinations.
2. Commit your changes and run `dotfleet plan`. If the plan is `blocked`,
   [resolve conflicts][choices] or fix the reported problem.
3. When the plan is `applicable`, run `dotfleet deploy` with the same options.
   Check that `dotfleet status` reports `clean`.

To deploy over SSH, [register a remote account][ssh] and pass its alias to
`plan`, `deploy` and `status`. Use `--all` to include your local account and
every registered remote.

## Guides

- [Configuration][configuration] covers paths, templates, merging and
  permissions.
- [Usage][usage] covers previews, choices, removals, accounts and automation.
- [Check][check] and [Publish][publish] define the test and release workflows.

## Acknowledgements and license

Built on Python, Git, OpenSSH, [Jinja](https://jinja.palletsprojects.com/) and
[tomlkit](https://tomlkit.readthedocs.io/).

Licensed under the [MIT License][mit].

[configuration]: https://github.com/delatorrejuanchi/dotfleet/blob/main/docs/configuration.md
[usage]: https://github.com/delatorrejuanchi/dotfleet/blob/main/docs/usage.md
[choices]: https://github.com/delatorrejuanchi/dotfleet/blob/main/docs/usage.md#resolving-conflicts
[ssh]: https://github.com/delatorrejuanchi/dotfleet/blob/main/docs/usage.md#remote-accounts
[check]: https://github.com/delatorrejuanchi/dotfleet/blob/main/.github/workflows/check.yml
[publish]: https://github.com/delatorrejuanchi/dotfleet/blob/main/.github/workflows/publish.yml
[mit]: https://github.com/delatorrejuanchi/dotfleet/blob/main/LICENSE
