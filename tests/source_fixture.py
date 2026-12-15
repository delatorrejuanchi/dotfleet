import atexit
import functools
import os
import pathlib
import shutil
import subprocess
import tempfile

from dotfleet import contract
from dotfleet.domain import routing, selection

SOURCE_CONFIGURATION = b"""\
schema_version = 1
source_id = "example/dotfiles"
exclude = ["README.md"]
"""


def target_definition(name: str = "workstation") -> routing.RemoteTarget:
    return routing.RemoteTarget(
        selection.RemoteAlias(name),
        contract.TargetIdentity.generate(),
        routing.SshAccessRoute(routing.SshDestination(f"{name}.private.example")),
    )


def fixture_git(repository: pathlib.Path, *arguments: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "core.fsync=none",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(repository),
            *arguments,
        ],
        env={
            **{
                key: value
                for key, value in os.environ.items()
                if not key.startswith("GIT_")
            },
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@functools.cache
def _empty_git_template() -> pathlib.Path:
    temp = tempfile.TemporaryDirectory()
    atexit.register(temp.cleanup)
    root = pathlib.Path(temp.name)
    fixture_git(root, "init", "--initial-branch=main")
    fixture_git(root, "config", "user.email", "test@example.com")
    fixture_git(root, "config", "user.name", "Dotfleet Test")
    return root / ".git"


class RepositoryFixture:
    def __init__(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self._temporary_directory.name)
        shutil.copytree(_empty_git_template(), self.path / ".git")
        self.write(".dotfleet/source.toml", SOURCE_CONFIGURATION)

    def close(self) -> None:
        self._temporary_directory.cleanup()

    def git(self, *arguments: str) -> str:
        return fixture_git(self.path, *arguments)

    def write(self, relative: str, content: bytes) -> None:
        path = self.path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def commit(self, message: str = "fixture") -> str:
        self.git("add", "--all")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")
