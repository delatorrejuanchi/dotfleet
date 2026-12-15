"""Retrieve the exact Check distributions selected by an annotated release tag."""

import hashlib
import json
import os
import pathlib
import re
import subprocess
import tarfile
import tomllib
import zipfile
from email.parser import BytesHeaderParser

DIST = pathlib.Path("dist")


def output(*command: str) -> str:
    return subprocess.check_output(command, text=True).strip()


def release_pins(tag: str, commit: str) -> dict[str, str]:
    ref = f"refs/tags/{tag}"
    if output("git", "cat-file", "-t", ref) != "tag":
        raise SystemExit(f"{tag} must be an annotated tag")
    if output("git", "rev-parse", f"{ref}^{{commit}}") != commit:
        raise SystemExit(f"{tag} does not point to the checked-out commit")
    message = output("git", "for-each-ref", "--format=%(trailers:only,unfold)", ref)
    pins = {}
    for name, pattern in (
        ("check-run-id", r"[1-9][0-9]*"),
        ("wheel-sha256", r"[a-f0-9]{64}"),
        ("sdist-sha256", r"[a-f0-9]{64}"),
    ):
        values = [
            value.strip()
            for line in message.split("\n")
            for key, separator, value in [line.partition(":")]
            if separator and key.strip().lower() == name
        ]
        if len(values) != 1 or not re.fullmatch(pattern, values[0]):
            raise SystemExit(f"{tag} needs exactly one valid {name} trailer")
        pins[name] = values[0]
    return pins


def download_check(repository: str, run_id: str, commit: str) -> None:
    run = json.loads(output("gh", "api", f"repos/{repository}/actions/runs/{run_id}"))
    expected = {
        "id": int(run_id),
        "path": ".github/workflows/check.yml",
        "event": "push",
        "head_sha": commit,
        "status": "completed",
        "conclusion": "success",
    }
    for key, value in expected.items():
        if run.get(key) != value:
            raise SystemExit(
                f"Check run {run_id}: expected {key}={value!r}, got {run.get(key)!r}"
            )
    DIST.mkdir()
    subprocess.run(
        [
            "gh",
            "run",
            "download",
            run_id,
            "--repo",
            repository,
            "--name",
            "dist",
            "--dir",
            DIST,
        ],
        check=True,
    )


def check_archive(
    names: list[str], roots: set[str], metadata: bytes, version: str
) -> None:
    for name in names:
        path = pathlib.PurePosixPath(name)
        if (
            not path.parts
            or path.parts[0] not in roots
            or ".." in path.parts
            or "__pycache__" in path.parts
            or name.endswith(".pyc")
        ):
            raise SystemExit(f"unexpected archive entry {name!r}")
    headers = BytesHeaderParser().parsebytes(metadata)
    if headers.get_all("Name") != ["dotfleet"] or headers.get_all("Version") != [
        version
    ]:
        raise SystemExit(f"expected dotfleet {version} in package metadata")


def verify_dist(version: str, pins: dict[str, str]) -> str:
    stem = f"dotfleet-{version}"
    wheel = DIST / f"{stem}-py3-none-any.whl"
    sdist = DIST / f"{stem}.tar.gz"
    sums = DIST / "SHA256SUMS"
    if set(DIST.iterdir()) != {wheel, sdist, sums}:
        raise SystemExit(f"expected only {wheel.name}, {sdist.name} and SHA256SUMS")
    checksums = []
    for path, key in ((wheel, "wheel-sha256"), (sdist, "sdist-sha256")):
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != pins[key]:
            raise SystemExit(f"{path.name} differs from the tag's {key}")
        checksums.append(f"{actual}  {path.name}")
    if sums.read_text().splitlines() != checksums:
        raise SystemExit("SHA256SUMS differs from the verified distributions")

    expected_license = subprocess.check_output(
        ["git", "cat-file", "blob", "HEAD:LICENSE"]
    )
    info = f"{stem}.dist-info"
    with zipfile.ZipFile(wheel) as package:
        license_path = f"{info}/licenses/LICENSE"
        if (
            package.namelist().count(license_path) != 1
            or package.read(license_path) != expected_license
        ):
            raise SystemExit("wheel must include the checked-in LICENSE")
        check_archive(
            package.namelist(),
            {"dotfleet", info},
            package.read(f"{info}/METADATA"),
            version,
        )
    with tarfile.open(sdist) as archive:
        license_path = f"{stem}/LICENSE"
        if (
            archive.getnames().count(license_path) != 1
            or (license_file := archive.extractfile(license_path)) is None
            or license_file.read() != expected_license
        ):
            raise SystemExit("source archive must include the checked-in LICENSE")
        metadata = archive.extractfile(f"{stem}/PKG-INFO")
        if metadata is None:
            raise SystemExit("missing source metadata")
        check_archive(archive.getnames(), {stem}, metadata.read(), version)
    return "\n".join(checksums)


def main() -> None:
    project = tomllib.loads(pathlib.Path("pyproject.toml").read_text())["project"]
    version = project["version"]
    tag = os.environ["GITHUB_REF_NAME"]
    if project["name"] != "dotfleet" or tag != f"v{version}":
        raise SystemExit(f"expected a release tag for dotfleet {version}, got {tag!r}")
    commit = output("git", "rev-parse", "HEAD")
    pins = release_pins(tag, commit)
    run_id = pins["check-run-id"]
    download_check(os.environ["GITHUB_REPOSITORY"], run_id, commit)
    checksums = verify_dist(version, pins)
    print(checksums)
    with pathlib.Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        summary.write(
            f"### Verified dotfleet {version} from Check {run_id} on `{commit}`\n\n"
            f"```text\n{checksums}\n```\n"
        )


if __name__ == "__main__":
    main()
