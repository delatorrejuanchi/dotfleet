"""Exercise the release tag contract using Git's own trailer parser."""

import contextlib
import pathlib
import runpy
import unittest

from tests import source_fixture


class ReleaseTagTests(unittest.TestCase):
    def test_only_a_unique_pin_in_the_trailer_block_selects_the_run(self) -> None:
        repo = source_fixture.RepositoryFixture()
        self.addCleanup(repo.close)
        commit = repo.commit()
        script = (
            pathlib.Path(__file__).resolve().parents[1] / ".github/verify_release.py"
        )
        release_pins = runpy.run_path(str(script))["release_pins"]
        message = (
            "Release\n\nCheck-Run-Id: 1\nThis is an earlier run.\n\n"
            f"wheel-sha256: {'a' * 64}\nsdist-sha256: {'b' * 64}\n"
        )
        run = "check-run-id: 2\n"
        cases = (
            (run, None),
            ("", "check-run-id"),
            (run * 2, "check-run-id"),
            ("see-also: notes\n  " + run, "check-run-id"),
            (run + "  continued", "check-run-id"),
            ("  continued\n" + run, "sdist-sha256"),
        )
        for index, (suffix, invalid) in enumerate(cases):
            with self.subTest(suffix=suffix), contextlib.chdir(repo.path):
                tag = f"test-{index}"
                repo.git("tag", "-a", tag, "-m", message + suffix)
                if invalid is None:
                    self.assertEqual(release_pins(tag, commit)["check-run-id"], "2")
                else:
                    with self.assertRaisesRegex(SystemExit, invalid):
                        release_pins(tag, commit)
