"""Invoke the distributed runtime through a framed entrypoint bound to a fixture."""

import collections.abc
import pathlib
import subprocess
import tempfile
import typing

from dotfleet.adapters import runtime_bundle

CRASH_EXIT_CODE = 91


def bundle(
    home: pathlib.Path,
    state: pathlib.Path | None,
    *,
    before_main: bytes = b"",
) -> bytes:
    """Build a child program whose only dispatch explicitly supplies this location."""
    temporary = pathlib.Path(tempfile.gettempdir()).resolve()
    for path in [home, *([] if state is None else [state])]:
        if temporary not in path.resolve().parents:
            raise ValueError(
                "streamed account fixture must live below the temporary directory"
            )
    resolved_home = str(home.resolve())
    if state is None:
        location_expr = f"accounts.AccountLocation.from_home(Path({resolved_home!r}))"
    else:
        location_expr = (
            f"accounts.AccountLocation(Path({resolved_home!r}), "
            f"Path({str(state.resolve())!r}))"
        )
    return (
        runtime_bundle.runtime_library()
        + before_main
        + (
            "from dotfleet.contract import accounts\n"
            "import os\n"
            "from pathlib import Path\n"
            f"location = {location_expr}\n"
            "raise SystemExit(engine.main(location=location))\n"
        ).encode()
    )


def shell_session(
    shell: str,
    home: pathlib.Path,
    environment: dict[str, str],
) -> collections.abc.Callable[[list[str], typing.BinaryIO], subprocess.Popen[bytes]]:
    """Run the exact two-way OpenSSH command through a disposable local login shell."""
    if pathlib.Path(tempfile.gettempdir()).resolve() not in home.resolve().parents:
        raise ValueError("session fixture requires a disposable account")

    def launch(command: list[str], errors: typing.BinaryIO) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [shell, "-c", command[-1]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            cwd=home,
            env=environment,
        )

    return launch
