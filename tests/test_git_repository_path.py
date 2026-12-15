"""Repository root framing preserves native filesystem path bytes."""

import os
import pathlib
import subprocess
import tempfile
import unittest

from dotfleet.adapters.git import GitRepository


class GitRepositoryPathTests(unittest.TestCase):
    def test_git_root_preserves_whitespace_and_line_endings_in_its_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            for name in (
                "source with spaces",
                "source ",
                "source\t",
                "source\r",
                "source\n",
                "source\r\nline\n",
            ):
                with self.subTest(name=repr(name)):
                    repository_path = root / name
                    repository_path.mkdir()
                    subprocess.run(
                        ["git", "-C", str(repository_path), "init", "--quiet"],
                        check=True,
                        capture_output=True,
                        env={
                            key: value
                            for key, value in os.environ.items()
                            if not key.startswith("GIT_")
                        },
                    )

                    repository = GitRepository(repository_path)

                    self.assertEqual(repository.path, repository_path.resolve())

    def test_native_aliases_select_the_reported_root_spelling(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            exercised = False
            for name, alternate_name in (("Repo", "repo"), ("caf\u00e9", "cafe\u0301")):
                with self.subTest(name=name, alternate_name=alternate_name):
                    repository_path = root / name
                    repository_path.mkdir()
                    subprocess.run(
                        ["git", "-C", str(repository_path), "init", "--quiet"],
                        check=True,
                        capture_output=True,
                        env={
                            key: value
                            for key, value in os.environ.items()
                            if not key.startswith("GIT_")
                        },
                    )
                    alternate = root / alternate_name
                    if not alternate.exists():
                        continue
                    self.assertTrue(alternate.samefile(repository_path))
                    exercised = True
                    repository = GitRepository(alternate)
                    self.assertEqual(repository.path, repository_path.resolve())

            if not exercised:
                self.skipTest("host filesystem has no tested case or Unicode aliases")

    def test_selection_uses_the_enclosing_source_and_stops_at_a_nested_checkout(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            subprocess.run(["git", "init", "-q", root], check=True)
            manifest = root / ".dotfleet"
            manifest.mkdir()
            (manifest / "source.toml").touch()
            inner = root / "nested"
            inner.mkdir()
            self.assertEqual(GitRepository.enclosing_source(inner).path, root.resolve())
            subprocess.run(["git", "init", "-q", inner], check=True)
            self.assertEqual(
                GitRepository.enclosing_source(inner).path, inner.resolve()
            )

    def test_a_real_subdirectory_is_not_the_repository_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            subprocess.run(
                ["git", "-C", str(root), "init", "--quiet"],
                check=True,
                capture_output=True,
                env={
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("GIT_")
                },
            )
            subdirectory = root / "subdirectory"
            subdirectory.mkdir()

            with self.assertRaisesRegex(ValueError, "Git repository root"):
                GitRepository(subdirectory)
