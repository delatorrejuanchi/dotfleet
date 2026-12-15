import os
import unittest
import unittest.mock

from dotfleet import contract
from dotfleet.adapters import git
from dotfleet.application import compile_source
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import base, failure, source
from tests import source_fixture
from tests.source_fixture import (
    SOURCE_CONFIGURATION,
    RepositoryFixture,
    target_definition,
)


class CommittedSourceTests(unittest.TestCase):
    def test_committed_selection_isolated_from_index_worktree_and_ignored_content(
        self,
    ) -> None:
        for mutation in (
            "staged and untracked",
            "untracked",
            "ignored",
            "tracked edit",
            "older commit",
        ):
            with self.subTest(mutation=mutation):
                fixture = RepositoryFixture()
                self.addCleanup(fixture.close)
                fixture.write("tracked", b"committed\n")
                if mutation == "ignored":
                    fixture.write(".gitignore", b"ignored/\n")
                first = fixture.commit("first")
                selected = None
                expected_head = first
                if mutation == "staged and untracked":
                    fixture.write("tracked", b"staged\n")
                    fixture.git("add", "tracked")
                    fixture.write("untracked", b"untracked\n")
                    selected = base.CommitSelector(first)
                elif mutation == "untracked":
                    fixture.write("untracked", b"content\n")
                elif mutation == "ignored":
                    fixture.write("ignored/cache", b"ambient\n")
                elif mutation == "tracked edit":
                    fixture.write("tracked", b"edited\n")
                else:
                    fixture.write("tracked", b"second\n")
                    expected_head = fixture.commit("second")
                    selected = base.CommitSelector(first)
                repository = git.GitRepository(fixture.path)
                if mutation == "tracked edit":
                    with self.assertRaises(failure.DirtyWorktreeError) as caught:
                        compile_source.read_deployment_source(repository, selected)
                    self.assertEqual(caught.exception.dirty_paths, ("tracked",))
                    continue
                committed, untracked = compile_source.read_deployment_source(
                    repository, selected
                )
                self.assertEqual(
                    untracked, ("untracked",) if mutation == "untracked" else ()
                )
                resources = {
                    resource.destination.value: resource
                    for resource in self.compile(committed).resources
                }
                tracked = resources["tracked"]
                assert isinstance(tracked, source.WholeFileResource)
                self.assertEqual(tracked.content, b"committed\n")
                self.assertNotIn("untracked", resources)
                self.assertNotIn("ignored/cache", resources)
                self.assertEqual(fixture.git("rev-parse", "HEAD"), expected_head)

    def test_revision_is_resolved_before_requiring_a_commit(self) -> None:
        first = self.fixture.commit()
        self.fixture.git("tag", "-a", "pinned", "-m", "selected")
        # Git treats an appended ^{commit} as part of a path. Here the
        # unintended path even points to a real commit in this repository.
        self.fixture.git(
            "update-index", "--add", "--cacheinfo", "160000", first, "old^{commit}"
        )
        self.fixture.git("commit", "-m", "add a gitlink")
        repository = git.GitRepository(self.fixture.path)
        with self.assertRaisesRegex(ValueError, "cannot resolve"):
            compile_source.read_committed_source(
                repository, base.CommitSelector("HEAD:old")
            )
        selected = compile_source.read_committed_source(
            repository, base.CommitSelector("pinned")
        )
        self.assertEqual(str(selected.source_revision.commit_oid), first)

    def test_git_replacements_cannot_change_selected_source_bytes_or_commit(
        self,
    ) -> None:
        for object_kind in ("blob", "commit"):
            with self.subTest(object_kind=object_kind):
                fixture = RepositoryFixture()
                self.addCleanup(fixture.close)
                fixture.write("value", b"original\n")
                original_commit = fixture.commit("original")
                if object_kind == "blob":
                    original = fixture.git("rev-parse", "HEAD:value")
                    fixture.write("replacement", b"replaced\n")
                    replacement = fixture.git("hash-object", "-w", "replacement")
                    fixture.git("replace", original, replacement)
                    selector = base.CommitSelector("HEAD")
                else:
                    fixture.write("value", b"replaced\n")
                    replacement = fixture.commit("replacement")
                    fixture.git("replace", original_commit, replacement)
                    selector = base.CommitSelector(original_commit)
                committed = compile_source.read_committed_source(
                    git.GitRepository(fixture.path), selector
                )
                desired = self.compile(committed)
                self.assertEqual(
                    str(committed.source_revision.commit_oid), original_commit
                )
                value = next(
                    resource
                    for resource in desired.resources
                    if resource.destination.value == "value"
                )
                assert isinstance(value, source.WholeFileResource)
                self.assertEqual(value.content, b"original\n")

    def test_a_plain_file_and_its_template_cannot_claim_one_destination(self) -> None:
        self.fixture.write("config", b"plain")
        self.fixture.write("config##template", b"{{ operating_system }}")
        self.fixture.commit()
        with self.assertRaisesRegex(ValueError, "unique.*config"):
            self.load()

    def test_case_aliases_in_git_block_even_on_a_case_insensitive_checkout(
        self,
    ) -> None:
        self.fixture.write("Foo/one", b"one\n")
        self.fixture.write("foo/two", b"two\n")
        self.fixture.git("add", "--all")
        blob = self.fixture.git("hash-object", "-w", str(self.fixture.path / "foo/two"))
        self.fixture.git("update-index", "--force-remove", "Foo/two")
        self.fixture.git(
            "update-index", "--add", "--cacheinfo", f"100644,{blob},foo/two"
        )
        self.fixture.git("commit", "-m", "preserve case-distinct source prefixes")
        with self.assertRaisesRegex(ValueError, "Foo"):
            self.load()

    def test_template_admission_names_each_rejected_expression(self) -> None:
        cases = (
            (
                "deep expression",
                "value##template",
                b"{{ " + b"not " * 1500 + b"true }}",
                "invalid template value##template",
            ),
            (
                "deep conditionals",
                "value##template",
                b"{% if operating_system %}" * 105 + b"x" + b"{% endif %}" * 105,
                "invalid template value##template",
            ),
            (
                "surrogate literal",
                "value##template",
                rb"{{ '\ud800' }}",
                "invalid template value##template",
            ),
            (
                "incompatible comparison",
                "value##template",
                b"{% if operating_system > 1 %}wrong{% endif %}",
                "invalid template value##template",
            ),
            (
                "unknown field",
                "value##template",
                b"{{ target_id }}",
                "value##template:.*field 'target_id'",
            ),
            (
                "nondeterministic filter",
                "value##template",
                b"{{ [1, 2] | random }}\n",
                "value##template",
            ),
            (
                "iterator output",
                "value##template",
                b"{{ [1, 2] | map('string') }}\n",
                "invalid template value##template",
            ),
            (
                "internal object coercion",
                "value##template",
                b'{{ self ~ "" }}\n',
                "invalid template value##template",
            ),
            (
                "literal collection output",
                "bad##template",
                b'{{ ["a", "b"] }}\n',
                "scalar value",
            ),
        )
        for label, path, content, detail in cases:
            with self.subTest(case=label):
                fixture = RepositoryFixture()
                self.addCleanup(fixture.close)
                fixture.write(path, content)
                fixture.commit()
                committed = compile_source.read_committed_source(
                    git.GitRepository(fixture.path)
                )
                with self.assertRaisesRegex(ValueError, detail):
                    self.compile(committed)

    def setUp(self) -> None:
        self.fixture = RepositoryFixture()
        self.definition = target_definition()

    def tearDown(self) -> None:
        self.fixture.close()

    def test_checkout_recognition_uses_committed_manifest_before_worktree_state(
        self,
    ) -> None:
        repository = git.GitRepository(self.fixture.path)
        with self.assertRaisesRegex(ValueError, "commit .dotfleet/source.toml"):
            compile_source.read_deployment_source(repository)
        earlier = self.fixture.commit()
        (self.fixture.path / ".dotfleet/source.toml").unlink()
        self.fixture.commit()
        self.fixture.write("draft", b"still editing")
        self.fixture.git("add", "draft")
        with self.assertRaisesRegex(ValueError, "source checkout"):
            compile_source.read_deployment_source(repository)
        with self.assertRaisesRegex(ValueError, "regular .dotfleet/source.toml"):
            compile_source.read_worktree_source(repository)
        selected = compile_source.read_committed_source(
            repository, base.CommitSelector(earlier)
        )
        self.assertEqual(str(selected.source_revision.commit_oid), earlier)

    def test_schema_versions_require_integer_one(self) -> None:
        for version in (b"true", b"1.0"):
            self.fixture.write(
                ".dotfleet/source.toml",
                SOURCE_CONFIGURATION.replace(
                    b"schema_version = 1", b"schema_version = " + version
                ),
            )
            self.fixture.commit()
            with self.assertRaisesRegex(
                ValueError, "schema_version: must be an integer"
            ):
                self.load()

    def load(self, commit_selector: str = "HEAD") -> compile_source.CommittedSource:
        return compile_source.read_committed_source(
            git.GitRepository(self.fixture.path),
            base.CommitSelector(commit_selector),
        )

    def compile(
        self, committed: compile_source.CommittedSource
    ) -> source.DesiredResourceSet:
        return compile_source.compile_source(
            committed, self.definition, accounts.OperatingSystem.LINUX
        )

    def test_compiles_modes_links_templates_and_structured_files(
        self,
    ) -> None:
        self.fixture.write("README.md", b"not deployed\n")
        self.fixture.write(
            ".dotfleet/source.toml",
            SOURCE_CONFIGURATION
            + b'[[rule]]\npaths = [".config/settings.json"]\nstrategy = "merge"\n'
            b'mode = "0600"\n',
        )
        self.fixture.write(".config/settings.json", b'{"source": true}\n')
        self.fixture.write("bin/tool", b"#!/bin/sh\n")
        (self.fixture.path / "bin/tool").chmod(0o755)
        self.fixture.write("profile", b"default\n")
        self.fixture.write(
            "greeting##template",
            b"{{ operating_system }}\n",
        )
        (self.fixture.path / "link").symlink_to("profile")
        self.fixture.commit()

        desired = self.compile(self.load())
        resources = {
            resource.destination.value: resource for resource in desired.resources
        }

        self.assertNotIn("README.md", resources)
        self.assertNotIn(".dotfleet/source.toml", resources)
        profile = resources["profile"]
        greeting = resources["greeting"]
        tool = resources["bin/tool"]
        keys = resources[".config/settings.json"]
        link = resources["link"]
        assert isinstance(profile, source.WholeFileResource)
        assert isinstance(greeting, source.WholeFileResource)
        assert isinstance(tool, source.WholeFileResource)
        assert isinstance(keys, source.DocumentResource)
        assert isinstance(link, source.SymbolicLinkResource)
        self.assertEqual(profile.content, b"default\n")
        self.assertEqual(greeting.content, b"linux\n")
        self.assertEqual(tool.mode, filesystem.FileMode(0o755))
        self.assertEqual(keys.mode, filesystem.FileMode(0o600))
        self.assertEqual(str(link.target), "profile")

    def test_worktree_and_commit_preserve_the_literal_symlink_target(self) -> None:
        target = "./a///b/"
        (self.fixture.path / "link").symlink_to(target)
        self.fixture.commit()
        worktree = compile_source.read_worktree_source(
            git.GitRepository(self.fixture.path)
        )
        checked = compile_source.compile_worktree(
            worktree, accounts.OperatingSystem.LINUX
        )
        self.assertEqual(checked.resources, self.compile(self.load()).resources)
        [link] = checked.resources
        assert isinstance(link, source.SymbolicLinkResource)
        self.assertEqual(str(link.target), target)

    def test_inherited_git_context_cannot_select_another_source(self) -> None:
        other = RepositoryFixture()
        try:
            self.fixture.write("value", b"configured repository\n")
            self.fixture.commit()
            other.write("value", b"ambient repository\n")
            other.commit()
            with unittest.mock.patch.dict(
                os.environ,
                {
                    "GIT_DIR": str(other.path / ".git"),
                    "GIT_WORK_TREE": str(other.path),
                    "GIT_INDEX_FILE": str(other.path / "unexpected-index"),
                },
            ):
                selected, _ = compile_source.read_deployment_source(
                    git.GitRepository(self.fixture.path)
                )
                desired = self.compile(selected)
            value = next(
                item for item in desired.resources if item.destination.value == "value"
            )
            assert isinstance(value, source.WholeFileResource)
            self.assertEqual(value.content, b"configured repository\n")
        finally:
            other.close()

    def _partial_clone(self) -> git.GitRepository:
        self.fixture.git("config", "uploadpack.allowFilter", "true")
        self.fixture.git("config", "uploadpack.allowAnySHA1InWant", "true")
        partial = RepositoryFixture()
        self.addCleanup(partial.close)
        clone = partial.path / "clone"
        partial.git(
            "clone",
            "--quiet",
            "--filter=blob:none",
            self.fixture.path.as_uri(),
            "clone",
        )
        return git.GitRepository(clone)

    def test_partial_clone_needs_only_the_selected_files_locally(self) -> None:
        self.fixture.write("value", b"active")
        self.fixture.write("README.md", b"old")
        earlier = base.CommitSelector(self.fixture.commit())
        self.fixture.write("value", b"new")
        self.fixture.write("README.md", b"new")
        self.fixture.commit()
        clone = self._partial_clone()

        with self.assertRaisesRegex(ValueError, "full clone"):
            compile_source.read_committed_source(clone, earlier)
        oid = self.fixture.git("rev-parse", f"{earlier}:value")
        missing = source_fixture.fixture_git(
            clone.path, "rev-list", "--objects", "--all", "--missing=print"
        )
        self.assertIn(f"?{oid}", missing.splitlines())

        # Fetch only the managed file, then take the origin offline.
        source_fixture.fixture_git(clone.path, "cat-file", "-e", oid)
        source_fixture.fixture_git(
            clone.path, "remote", "set-url", "origin", (clone.path / "offline").as_uri()
        )
        selected = compile_source.read_committed_source(clone, earlier)
        [resource] = self.compile(selected).resources
        assert isinstance(resource, source.WholeFileResource)
        self.assertEqual(resource.content, b"active")

    def test_directory_modifiers_and_disguised_control_paths_are_rejected(self) -> None:
        for path, message in (
            ("file##unknown", "unknown source modifier"),
            ("file##template##template", "unknown source modifier"),
            ("dir##template/config", "modifiers belong on the filename"),
            (".DOTFLEET##template", "control namespace"),
            ("README.md##template/nested", "modifiers belong on the filename"),
        ):
            with self.subTest(path=path):
                self.fixture.write(path, b"content\n")
                self.fixture.commit()
                with self.assertRaisesRegex(ValueError, message):
                    self.compile(self.load())
                (self.fixture.path / path).unlink()

    def test_template_preserves_its_uniform_line_endings(self) -> None:
        for newline in (b"\n", b"\r\n", b"\r"):
            with self.subTest(newline=newline):
                self.fixture.write(
                    "value##template",
                    b"hello" + newline + b"{{ operating_system }}" + newline,
                )
                self.fixture.commit()
                value = self.compile(self.load()).resources[0]
                assert isinstance(value, source.WholeFileResource)
                self.assertEqual(value.content, b"hello" + newline + b"linux" + newline)
        self.fixture.write("value##template", b"one\r\ntwo\n")
        self.fixture.commit()
        with self.assertRaisesRegex(ValueError, "mixed line endings"):
            self.compile(self.load())

    def test_draft_layout_matches_the_commit_after_files_and_directories_swap(
        self,
    ) -> None:
        self.fixture.write("shell", b"old")
        self.fixture.write("editor/init", b"old")
        self.fixture.commit()
        (self.fixture.path / "shell").unlink()
        self.fixture.write("shell/env", b"new shell config")
        (self.fixture.path / "editor/init").unlink()
        (self.fixture.path / "editor").rmdir()
        self.fixture.write("editor", b"new editor config")

        draft = compile_source.read_worktree_source(
            git.GitRepository(self.fixture.path)
        )
        resources = compile_source.compile_worktree(
            draft, accounts.OperatingSystem.LINUX
        ).resources
        self.assertEqual(
            [str(item.destination) for item in resources], ["editor", "shell/env"]
        )
        self.fixture.commit()
        self.assertEqual(resources, self.compile(self.load()).resources)

    def test_draft_sees_a_deleted_then_replaced_submodule(self) -> None:
        self.fixture.commit()
        self.fixture.git("clone", "--quiet", ".", "vendor")
        self.fixture.commit("record gitlink")
        repository = git.GitRepository(self.fixture.path)
        (self.fixture.path / "vendor").rename(self.fixture.path / ".git/saved")
        self.assertEqual(
            compile_source.read_worktree_source(repository).layout.files, ()
        )

        self.fixture.write("vendor", b"now a file")
        draft = compile_source.read_worktree_source(repository)
        self.fixture.commit()
        self.assertEqual(draft.layout, self.load().layout)

    def test_worktree_check_compiles_git_visible_files(self) -> None:
        self.fixture.write(".gitignore", b"ignored/\n")
        self.fixture.write("modified", b"committed\n")
        self.fixture.write("deleted", b"deleted\n")
        self.fixture.commit()
        self.fixture.write("modified", b"working\n")
        (self.fixture.path / "deleted").unlink()
        self.fixture.write("untracked", b"untracked\n")
        self.fixture.write("ignored/cache", b"ignored\n")

        worktree = compile_source.read_worktree_source(
            git.GitRepository(self.fixture.path)
        )
        compilation = compile_source.compile_worktree(
            worktree, accounts.OperatingSystem.LINUX
        )
        resources = {
            resource.destination.value: resource for resource in compilation.resources
        }

        modified = resources["modified"]
        assert isinstance(modified, source.WholeFileResource)
        self.assertEqual(modified.content, b"working\n")
        self.assertIn("untracked", resources)
        self.assertNotIn("deleted", resources)
        self.assertNotIn("ignored/cache", resources)

    def test_exclusions_match_source_paths_and_template_destinations(
        self,
    ) -> None:
        self.fixture.write(
            ".dotfleet/source.toml",
            SOURCE_CONFIGURATION.replace(
                b'exclude = ["README.md"]',
                b'exclude = ["README.md", ".cache", "secrets?.txt", '
                b'"[ab].tmp", ".config/*.json"]',
            ),
        )
        for path in (
            "README.md##template",
            ".cache/flat",
            ".cache/notes##draft",
            ".cache/nested/entry##template",
            "secrets1.txt",
            "secrets2.txt##template",
            "a.tmp",
            "b.tmp##template",
            ".config/settings.json",
        ):
            self.fixture.write(path, b"excluded; not valid JSON\n")
        for path in (".cacheable/kept", "secrets12.txt", "c.tmp"):
            self.fixture.write(path, b"kept\n")
        self.fixture.commit()
        desired = self.compile(self.load())
        self.assertEqual(
            tuple(resource.destination.value for resource in desired.resources),
            (".cacheable/kept", "c.tmp", "secrets12.txt"),
        )

    def test_manifest_validation_aggregates_all_field_path_errors(self) -> None:
        self.fixture.write(
            ".dotfleet/source.toml",
            b"""\
schema_version = 2
extra_top = true
exclude = ["ok", 42, "../outside"]
[defaults]
strategy = false
mode = "0300"
format = "json"

[[rule]]
strategy = "bogus"
mode = 600
extra_rule = true
""",
        )
        self.fixture.commit()
        with self.assertRaises(ValueError) as raised:
            self.load()
        message = str(raised.exception)
        for expected in (
            "extra_top: unexpected field",
            "schema_version: must be 1",
            "source_id: field required",
            "exclude.1: must be a string",
            "exclude.2:",
            "defaults.strategy: must be replace or merge",
            "defaults.mode: file mode must be an owner-readable integer",
            "defaults.format: unexpected field",
            "rule.0.extra_rule: unexpected field",
            "rule.0.paths: must be a nonempty list of paths",
            "rule.0.strategy: must be replace or merge",
            "rule.0.mode: must be a string",
        ):
            self.assertIn(expected, message)

    def test_unknown_reserved_source_paths_are_rejected(self) -> None:
        self.fixture.write(".dotfleet/bootstrap.toml", b"obsolete = true\n")
        self.fixture.commit()

        with self.assertRaisesRegex(ValueError, "unknown reserved source path"):
            self.load()

    def test_invalid_structured_file_is_rejected_during_compilation(self) -> None:
        self.fixture.write(
            ".dotfleet/source.toml",
            SOURCE_CONFIGURATION
            + b'[[rule]]\npaths = [".config/settings.json"]\nstrategy = "merge"\n'
            b'mode = "0600"\n',
        )
        self.fixture.write(".config/settings.json", b"{invalid")
        self.fixture.commit()

        with self.assertRaisesRegex(
            ValueError, r"invalid \.config/settings\.json:.*JSON"
        ):
            self.compile(self.load())

    def test_git_submodule_must_be_excluded_in_both_worktree_and_commit(self) -> None:
        self.fixture.commit()
        self.fixture.git("clone", "--quiet", ".", "submodule")
        self.fixture.commit("record gitlink")

        for excluded in (False, True):
            if excluded:
                configuration = self.fixture.path / ".dotfleet/source.toml"
                configuration.write_bytes(
                    configuration.read_bytes().replace(
                        b'exclude = ["README.md"]',
                        b'exclude = ["README.md", "submodule"]',
                    )
                )
                self.fixture.git("add", ".dotfleet/source.toml")
                self.fixture.git("commit", "-m", "exclude gitlink")
            repository = git.GitRepository(self.fixture.path)
            for read in (
                compile_source.read_committed_source,
                compile_source.read_worktree_source,
            ):
                with self.subTest(excluded=excluded, reader=read.__name__):
                    if excluded:
                        self.assertEqual(
                            read(repository).layout.skipped,
                            (
                                compile_source.SkippedSource(
                                    "submodule", "excluded by submodule"
                                ),
                            ),
                        )
                    else:
                        with self.assertRaisesRegex(ValueError, "exclude its path"):
                            read(repository)

        self.fixture.write("submodule/local", b"untracked")
        self.fixture.write("submodule/.dotfleet/source.toml", b"local change")
        _, warnings = compile_source.read_deployment_source(repository)
        self.assertEqual(warnings, ())

        self.fixture.git(
            "-C",
            "submodule",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-am",
            "move submodule HEAD",
        )
        with self.assertRaises(failure.DirtyWorktreeError) as caught:
            compile_source.read_deployment_source(repository)
        self.assertEqual(caught.exception.dirty_paths, ("submodule",))

    def test_rules_inherit_each_field_from_the_nearest_literal_destination(
        self,
    ) -> None:
        self.fixture.write(
            ".dotfleet/source.toml",
            SOURCE_CONFIGURATION
            + b"""\
[defaults]
strategy = "merge"
mode = "0640"

[[rule]]
paths = ["app/private/run", "app/raw.toml"]
strategy = "replace"

[[rule]]
paths = ["app/private/"]
mode = "0600"

[[rule]]
paths = ["app/"]
mode = "0644"
""",
        )
        self.fixture.write("top.toml", b"key = 1")
        self.fixture.write("app/raw.toml", b"not TOML")
        self.fixture.write("app/private/run", b"#!/bin/sh")
        (self.fixture.path / "app/private/run").chmod(0o755)
        self.fixture.write(
            "app/private/group.conf.JSON##template", b'{"os":"{{ operating_system }}"}'
        )
        (self.fixture.path / "app/private/link").symlink_to("run")
        self.fixture.commit()
        resources = {str(r.destination): r for r in self.compile(self.load()).resources}
        self.assertEqual(
            {
                path: (r.resource_kind, str(r.mode))
                for path, r in resources.items()
                if not isinstance(r, source.SymbolicLinkResource)
            },
            {
                "top.toml": (contract.ResourceKind.TOML, "0640"),
                "app/raw.toml": (contract.ResourceKind.WHOLE_FILE, "0644"),
                "app/private/run": (contract.ResourceKind.WHOLE_FILE, "0600"),
                "app/private/group.conf.JSON": (
                    contract.ResourceKind.JSON,
                    "0600",
                ),
            },
        )
        self.assertIsInstance(
            resources["app/private/link"], source.SymbolicLinkResource
        )

    def test_git_execute_bit_only_changes_the_implicit_mode_of_a_whole_file(
        self,
    ) -> None:
        self.fixture.write(
            ".dotfleet/source.toml",
            SOURCE_CONFIGURATION
            + b'[[rule]]\npaths = ["doc.json"]\nstrategy = "merge"\n',
        )
        for path in ("doc.json", "run"):
            self.fixture.write(path, b"{}")
            (self.fixture.path / path).chmod(0o755)
        self.fixture.commit()
        doc, run = self.compile(self.load()).resources
        assert isinstance(doc, source.DocumentResource)
        assert isinstance(run, source.WholeFileResource)
        self.assertEqual(doc.mode, filesystem.FileMode(0o644))
        self.assertEqual(run.mode, filesystem.FileMode(0o755))

    def test_merge_requires_a_supported_final_suffix_after_inheritance(self) -> None:
        self.fixture.write("dir/name.json.bak##template", b"{}")
        for declaration in (
            b"[defaults]",
            b'[[rule]]\npaths = ["dir/"]',
            b'[[rule]]\npaths = ["dir/name.json.bak"]',
        ):
            with self.subTest(declaration=declaration):
                self.fixture.write(
                    ".dotfleet/source.toml",
                    SOURCE_CONFIGURATION + declaration + b'\nstrategy = "merge"\n',
                )
                self.fixture.commit()
                with self.assertRaisesRegex(
                    ValueError, "name.json.bak.*merge requires"
                ):
                    self.load()

    def test_rules_must_name_an_included_regular_file_or_its_directory(self) -> None:
        self.fixture.write("dir/a.toml", b"key = 1")
        self.fixture.write("README.md", b"excluded")
        (self.fixture.path / "link").symlink_to("dir/a.toml")
        for path in ("link", "README.md", "dir", "dir/*.toml", "dir/a.toml/"):
            with self.subTest(path=path):
                self.fixture.write(
                    ".dotfleet/source.toml",
                    SOURCE_CONFIGURATION
                    + f'[[rule]]\npaths = ["{path}"]\nmode = "0600"\n'.encode(),
                )
                with self.assertRaisesRegex(
                    ValueError, "symbolic link|no included regular file"
                ):
                    compile_source.read_worktree_source(
                        git.GitRepository(self.fixture.path)
                    )

    def test_template_list_and_tuple_membership_literals(self) -> None:
        self.fixture.write(
            "pkg##template",
            b'{% if operating_system in ["linux"] %}linux{% endif %}'
            b'{% if operating_system in ("linux", "darwin") %}-ok{% endif %}\n',
        )
        self.fixture.commit()
        by_dest = {r.destination.value: r for r in self.compile(self.load()).resources}
        assert isinstance(by_dest["pkg"], source.WholeFileResource)
        self.assertEqual(by_dest["pkg"].content, b"linux-ok\n")

    def test_worktree_and_committed_compilation_share_collision_rules(self) -> None:
        self.fixture.write("config##template", b"a")
        self.fixture.write("config/child", b"b")
        self.fixture.commit()
        repository = git.GitRepository(self.fixture.path)
        with self.assertRaisesRegex(ValueError, "contain another"):
            compile_source.read_worktree_source(repository)
        with self.assertRaisesRegex(ValueError, "contain another"):
            compile_source.read_committed_source(repository)

    def test_rule_for_a_literal_hash_before_the_template_suffix(self) -> None:
        self.fixture.write(
            ".dotfleet/source.toml",
            SOURCE_CONFIGURATION + b'[[rule]]\npaths = ["private#"]\nmode = "0600"\n',
        )
        self.fixture.write("private###template", b"b")
        worktree = compile_source.read_worktree_source(
            git.GitRepository(self.fixture.path)
        )
        checked = compile_source.compile_worktree(
            worktree, accounts.OperatingSystem.LINUX
        )
        [resource] = checked.resources
        assert isinstance(resource, source.WholeFileResource)
        self.assertEqual(resource.destination.value, "private#")
        self.assertEqual(resource.mode, filesystem.FileMode(0o600))


if __name__ == "__main__":
    unittest.main()
