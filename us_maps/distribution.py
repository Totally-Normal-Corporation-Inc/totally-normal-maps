"""Publish and load the pinned national US catalogue using the shared ZIP transport."""
import argparse
from pathlib import Path

from totally_normal_maps.catalogue import CatalogueError, read_json
from totally_normal_maps.distribution import read_lock, unpack_dataset, write_distribution
from totally_normal_maps.releases import HEX, MAX_FILE_BYTES
from . import pilot
from .deployment import read_pin

NOTICE = Path(__file__).with_name("NOTICE.md")
ASSET = "us-national-tiger.zip"


def validate_manifest(manifest):
    if (not isinstance(manifest, dict) or set(manifest) != {"format", "files"}
            or manifest["format"] != pilot.NATIONAL_FORMAT or not isinstance(manifest["files"], dict)
            or set(manifest["files"]) != set(pilot.release_files(pilot.NATIONAL_FORMAT))):
        raise CatalogueError("Expected the exact national US release inventory.")
    for spec in manifest["files"].values():
        if (not isinstance(spec, dict) or set(spec) != {"bytes", "sha256"} or type(spec["bytes"]) is not int
                or not 0 < spec["bytes"] <= MAX_FILE_BYTES or not isinstance(spec["sha256"], str)
                or HEX.fullmatch(spec["sha256"]) is None):
            raise CatalogueError("Invalid US release member size or digest.")
    return manifest


def selected_source(root):
    directory = root / ".local/us-national/candidate"
    if any(p.is_symlink() for p in (directory, *directory.parents) if p.is_relative_to(root)):
        raise CatalogueError("The selected US release must not contain symlinks in its path.")
    pin = read_pin("current")
    validate_manifest(read_json(directory / "manifest.json"))
    return directory, pilot.verify(directory, pin["manifest_sha256"])


def package_dataset(source, output, *, manifest_sha256, repository, tag, notice):
    version = pilot.verify(source, manifest_sha256)
    manifest = validate_manifest(read_json(source / "manifest.json"))
    return write_distribution(source, output, files=manifest["files"], asset=ASSET, version=version,
                              repository=repository, tag=tag, notice=notice, usage=(
                                  "Totally Normal Maps US national Census dataset\n\n"
                                  f"Verify with python -m us_maps.pilot verify dataset --version {version}\n"
                                  "See NOTICE.md and dataset/sources.json for credits and source information.\n"))


def unpack_current(lock, output, *, archive=None):
    pin = read_pin("current")
    if (lock["manifest_sha256"] != pin["manifest_sha256"] or pin["format"] != pilot.NATIONAL_FORMAT
            or lock["asset"] != ASSET or not lock["tag"].startswith("dataset-us-")):
        raise CatalogueError("US distribution differs from the current national release pin.")
    return unpack_dataset(lock, output, archive=archive, manifest_validator=validate_manifest,
                          release_verifier=pilot.verify)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    unpack_current(read_lock(args.lock), args.output)
