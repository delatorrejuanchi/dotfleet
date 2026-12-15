"""Create an existing account in an explicitly isolated test state directory."""

import pathlib

from dotfleet.contract import accounts, claims
from dotfleet.target_runtime import account, files


def seed_source(root: pathlib.Path, enrollment: accounts.TargetEnrollment) -> None:
    """Give tests an accepted, untouched source without fabricating a deployment."""
    files.ensure_private_dir(root)
    with account.account_lock(root):
        current = account.read_enrollment(root)
        if current is not None:
            account.verify_account(current, enrollment.target_identity)
        else:
            account.write_enrollment(root, enrollment.target_identity)
        if not account.ledger_path(root, enrollment.source_id).exists():
            account.write_ledger(root, claims.Ledger.empty(enrollment))
        account.accept_source(root, enrollment)
