# Configuration

Commit `.dotfleet/source.toml` at the repository root. Set `schema_version` to
`1` and `source_id` to a lowercase identifier for this repository.

Each account records decisions by `source_id`. Give independent repositories
different IDs. Otherwise, deploying one can remove files installed by the
other. With different IDs, each source sees the other's changes as local edits.

## Paths

Dotfleet maps repository paths to the same paths under the home directory. It
strips `##template` from [templates][templates]. Reserve `.dotfleet/` for
`source.toml`. Keep destinations outside the checkout and [account
state][state].

Use the top-level `exclude` array to skip repository paths or destinations.
Patterns are relative, case-sensitive globs without leading or trailing
slashes. Wildcards can match `/`. A literal directory name excludes its
contents. Exclude submodules by repository path.

## File rules

Set `strategy` and [`mode`][permissions] in `[defaults]` or override either in
a `[[rule]]` table. Specify at least one field in each table you include.

| Strategy              | What Dotfleet manages                             |
| --------------------- | ------------------------------------------------- |
| `"replace"` (default) | The whole file                                    |
| `"merge"`             | Values by key in a [JSON or TOML document][merge] |

Both strategies respect local edits.

Each `[[rule]]` needs a `paths` array of literal destinations. End a path with
`/` to select all regular files beneath a directory. Each path must select at
least one included file and may appear only once.

The nearest definition of each field wins. Dotfleet checks the file, then its
parent directories from nearest to farthest, then `[defaults]`. Rule order
doesn't matter. File rules never apply to symbolic links.

### Merging

`"merge"` selects the parser from the destination's `.json` or `.toml`
extension, ignoring case. Any other extension is an error. Documents must be
valid UTF-8. Dotfleet preserves unrelated keys.

Nested keys merge independently. Arrays count as one value. An empty table
declares its presence. Dropping a key [can remove it][remove] on deployment.
Formatting alone won't trigger a write.

- **JSON** requires an object with unique keys, no comments and no trailing
  commas. `null` differs from a missing key. Rewrites use two-space
  indentation.
- **TOML** must be readable by the controller's Python and the application. Use
  TOML 1.0 for Python 3.14. Removing a key can remove its inline comment.

[Withdraw the path][switch] before changing strategies or switching between a
file and a symbolic link.

### Permissions

Set `mode` to a four-digit octal string with owner read access and no special
bits. The default is `"0644"`, or `"0755"` for an executable file in Git with
the `"replace"` strategy. An explicit mode overrides Git, including execute
bits, even when inherited.

- **Replace** sets the exact mode. Contents and permissions are [one
  choice][choices]. Widening access or changing execute bits requires approval.
- **Merge** sets the mode on creation and limits permissions on an existing
  document. Dotfleet can tighten permissions even when you keep an installed
  value. Special bits or missing owner read access block deployment.

## Templates

Append `##template` to the filename and commit only the template. Dotfleet
renders it before applying the file strategy. An empty result still declares a
file.

Use `{{ operating_system }}` to insert `darwin` or `linux`. Use
`{% if condition %}` and `{% endif %}` for conditional content. Conditions
support `elif`, `else`, comparisons, `and`, `or`, `not` and membership in lists
or tuples. Loops, calls, filters and attribute access are unavailable.

## Files and links

Dotfleet reads committed files before Git applies checkout filters. It creates
missing directories with mode `0700`. Writing contents replaces the file and
doesn't preserve ownership, extended attributes or access control lists.
Multiple hard links block management.

Commit relative UTF-8 symbolic links pointing within the home directory.
Dotfleet manages the link itself and follows links in parent directories, even
outside the home directory. Check where they lead.

Before a case-only rename or a change to a parent link, [deploy the removal of
the old path][remove] to each account.

[choices]: usage.md#resolving-conflicts
[merge]: #merging
[permissions]: #permissions
[remove]: usage.md#removing-files-and-keys
[state]: usage.md#account-state
[switch]: usage.md#changing-how-a-path-is-managed
[templates]: #templates
