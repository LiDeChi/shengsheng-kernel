"""Verify the supplied S4.1 archives. After checkout, run with --seal once to restore 0444."""
import argparse
import hashlib
import io
import json
import stat
from pathlib import Path
from zipfile import ZipFile


ARCHIVE = Path(__file__).resolve().parents[1] / "artifacts/S4.1"
MANIFEST = "manifest.sha256"
# Pin the original list as well as checking its entries. Never regenerate it at runtime.
DIGEST = "d8c766453c3de12c54ceb3803b4806059bcaeb8dc9c4411595eb50a6af90ed74"
SAMPLES = ("baseline", "S3", "S3-initial")


def verify_archive(*, seal=False):
    if ARCHIVE.resolve() != ARCHIVE:
        raise ValueError(f"Archive directory is a symlink: {ARCHIVE}")

    def read(name, expected):
        path = ARCHIVE / name
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode) or (not seal and stat.S_IMODE(mode) != 0o444):
            raise ValueError(f"Expected a regular 0444 file: {path}")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"Archive SHA-256 mismatch: {path}")
        return data

    manifest = read(MANIFEST, DIGEST)
    entries = [line.split("  ", 1) for line in manifest.decode().splitlines()]
    archives = {name: read(name, digest) for digest, name in entries}
    if seal:
        for name in (MANIFEST, *archives):
            (ARCHIVE / name).chmod(0o444)
    return archives["回放与对照.zip"]


def sample(data, name, body, project):
    """Use only inputs from the pinned ZIP or a byte-identical, stopped copy."""
    with ZipFile(io.BytesIO(data)) as archive:
        def report(key):
            return json.loads(archive.read(f"{key}/summary.json"))

        if name is None:
            digest = hashlib.sha256((body / "log/events.jsonl").read_bytes()).hexdigest()
            name = next((k for k in SAMPLES if report(k)["events_sha256"] == digest), None)
            if not name:
                raise ValueError("Event log does not match any archived trajectory")
        summary = report(name)
        if project != summary["project"]:
            raise ValueError("Project does not match the archived trajectory")
        replay = json.loads(archive.read(f"{name}/replay-before.json"))
        files = {p.removeprefix(name + "/"): archive.read(p) for p in archive.namelist()
                 if p.startswith((f"{name}/body/", f"{name}/paper/"))}
    return name, summary["steps"], replay, files


def check_inputs(root, files, *, after=False):
    """Replay appends metering. Evolution writes trial records and can select a policy."""
    for folder in (root / "body", root / "paper"):
        if folder.is_symlink():
            raise ValueError(f"Unexpected symlink: {folder}")
        for path in folder.rglob("*"):
            rel = path.relative_to(root).as_posix()
            if path.is_symlink() or (not path.is_dir() and rel not in files and
                                     not (after and rel.startswith("body/desk/evolution/"))):
                raise ValueError(f"Unexpected contrast input: {path}")
    for rel, expected in files.items():
        content = (root / rel).read_bytes()
        if after and rel == "body/ledger/costs.jsonl":
            content = content[:len(expected)]
        if content != expected:
            raise ValueError(f"Contrast input differs from the archive: {rel}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seal", action="store_true", help="restore 0444 only after verifying all digests")
    verify_archive(seal=parser.parse_args().seal)
    print("S4.1 archive verified")
