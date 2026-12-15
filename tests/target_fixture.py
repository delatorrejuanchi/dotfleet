"""An enrolled Dotfleet account in a disposable home and state directory."""

import pathlib
import tempfile
import uuid

from dotfleet import contract
from dotfleet.adapters import target_client, target_transport
from dotfleet.contract import accounts, filesystem
from dotfleet.domain import (
    base,
    deployment,
    routing,
    source,
)
from dotfleet.domain import policy as policy_domain
from tests.account_fixture import seed_source

SOURCE_ID = contract.SourceId("example/dotfiles")
TARGET_IDENTITY = contract.TargetIdentity(
    uuid.UUID("11111111-1111-4111-8111-111111111111")
)
ENROLLMENT = accounts.TargetEnrollment(SOURCE_ID, TARGET_IDENTITY)
MODE = filesystem.FileMode(0o600)


def source_revision(character: str) -> source.SourceRevision:
    return source.SourceRevision(
        source_id=SOURCE_ID,
        commit_oid=base.CommitOid(character * 40),
    )


class TargetFixture:
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.new_account()

    def new_account(self) -> None:
        """Give each subtest an independent home and state under this fixture."""
        root = pathlib.Path(tempfile.mkdtemp(dir=self.temporary_directory.name))
        self.home = root / "home"
        self.state = root / "state"
        self.home.mkdir()
        self.location = accounts.AccountLocation(
            self.home.resolve(), self.state.resolve()
        )
        self.target = self.make_target()
        seed_source(self.state, ENROLLMENT)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def make_target(self) -> target_client.TargetClient:
        return target_client.TargetClient(
            target_transport.LocalRuntimeTransport(self.location),
            ENROLLMENT,
        )

    def prepare(
        self,
        resources: tuple[source.DesiredResource, ...],
        revision_character: str,
        target: target_client.TargetClient | None = None,
        *,
        policy: policy_domain.ResolutionPolicy = policy_domain.DEFAULT_POLICY,
    ) -> deployment.TargetPlan:
        selected_target = self.target if target is None else target
        ordered = tuple(sorted(resources, key=lambda resource: resource.destination))
        inspection = selected_target.inspect(
            tuple(resource.destination for resource in ordered)
        )
        desired = source.DesiredResourceSet(
            source_revision(revision_character),
            routing.LocalTarget(
                inspection.target_observation.enrollment.target_identity
            ),
            inspection.target_observation.operating_system,
            ordered,
        )
        return deployment.TargetPlan(
            desired,
            inspection,
            resolution_policy=policy,
        )

    def deploy(
        self,
        resources: tuple[source.DesiredResource, ...],
        revision_character: str,
        *,
        policy: policy_domain.ResolutionPolicy = policy_domain.DEFAULT_POLICY,
    ) -> deployment.ApplyOutcome:
        return self.target.apply(
            self.prepare(resources, revision_character, policy=policy)
        )

    def whole_file(
        self, content: bytes, path: str = ".config/tool/config"
    ) -> source.WholeFileResource:
        return source.WholeFileResource(filesystem.DestinationPath(path), content, MODE)
