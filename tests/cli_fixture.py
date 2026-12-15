"""A source checkout and a controller bound to a disposable account."""

import atexit
import functools
import io
import json
import os
import pathlib
import shutil
import tempfile
import unittest.mock
import uuid

from dotfleet import contract
from dotfleet.application.controller import Controller
from dotfleet.cli import commands
from dotfleet.contract import accounts
from dotfleet.domain import routing, selection
from tests.account_fixture import seed_source
from tests.source_fixture import fixture_git


@functools.cache
def _cli_source_template() -> pathlib.Path:
    temp = tempfile.TemporaryDirectory()
    atexit.register(temp.cleanup)
    repo = pathlib.Path(temp.name) / "source"
    repo.mkdir()
    fixture_git(repo, "init", "--initial-branch=main")
    fixture_git(repo, "config", "user.email", "test@example.com")
    fixture_git(repo, "config", "user.name", "Dotfleet Test")
    (repo / ".dotfleet").mkdir()
    (repo / ".dotfleet" / "source.toml").write_text(
        'schema_version = 1\nsource_id = "example/dotfiles"\n'
    )
    (repo / "managed").write_text("desired\n")
    fixture_git(repo, "add", "--all")
    fixture_git(repo, "commit", "-m", "fixture")
    return repo


class CliFixture:
    def __init__(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.temporary_directory.name)
        self.tools = root / "fixture-bin"
        self.tools.mkdir()
        ssh = self.tools / "ssh"
        ssh.write_text('#!/bin/sh\n: > "$0.called"\nexit 97\n')
        ssh.chmod(0o700)
        self.repository = root / "source"
        self.home = root / "home"
        self.state = root / "state"
        shutil.copytree(_cli_source_template(), self.repository)
        self.home.mkdir()
        self.location = accounts.AccountLocation(
            self.home.resolve(), self.state.resolve()
        )
        self.controller = Controller(self.location)
        self.source_id = contract.SourceId("example/dotfiles")
        self.identity = contract.TargetIdentity(
            uuid.UUID("11111111-1111-4111-8111-111111111111")
        )
        enrollment = accounts.TargetEnrollment(self.source_id, self.identity)
        seed_source(self.state, enrollment)

    def add_ssh_peer(self) -> None:
        self.controller.registry.save_verified(
            routing.RemoteTarget(
                selection.RemoteAlias("peer"),
                contract.TargetIdentity(
                    uuid.UUID("22222222-2222-4222-8222-222222222222")
                ),
                routing.SshAccessRoute(routing.SshDestination("peer.example")),
            ),
            previous=None,
        )

    def close(self) -> None:
        self.temporary_directory.cleanup()

    def git(self, *arguments: str) -> str:
        return fixture_git(self.repository, *arguments)

    def write(self, relative: str, content: str) -> None:
        path = self.repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def commit(self, message: str) -> None:
        self.git("add", "--all")
        self.git("commit", "-m", message)

    def configure_merge(self, *paths: str, mode: str | None = None) -> None:
        manifest = f'schema_version = 1\nsource_id = "{self.source_id}"\n'
        if paths:
            manifest += f'[[rule]]\npaths = {json.dumps(paths)}\nstrategy = "merge"\n'
            if mode is not None:
                manifest += f'mode = "{mode}"\n'
        self.write(".dotfleet/source.toml", manifest)

    def run(self, arguments: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        cwd = self.repository if self.repository.exists() else self.home
        with unittest.mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "XDG_STATE_HOME": str(self.home / ".local/state"),
                "XDG_CACHE_HOME": str(self.home / ".cache"),
                "PATH": str(self.tools)
                + os.pathsep
                + os.environ.get("PATH", os.defpath),
            },
        ):
            status = commands.main(
                arguments,
                stdout=stdout,
                stderr=stderr,
                cwd=cwd,
                controller=self.controller,
            )
        if (self.tools / "ssh.called").exists():
            raise AssertionError(
                "CLI fixture reached real SSH without an injected transport"
            )
        return status, stdout.getvalue(), stderr.getvalue()
