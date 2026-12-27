"""Bring unchanged S4 starter scripts forward without replacing a mind's own work."""

from pathlib import Path

from shengsheng.body import DESIGNER, sha256

SEED = Path(__file__).resolve().parents[1] / "shengsheng/seed"
# Exact source bytes of origin/wip/s4-2d, commit b30a0b8. New helpers have no prior file.
S4 = {
    "assemble.js": "4b0551e201495b7d298f17d020c5d4212b2a3d200a388568458ba709a4615dd9",
    "on_signal.js": "3d9cd76c76c5bd8205a0b26621e03bb9bc53d63e95b4a6a21c850cb42d2c8985",
    "habitat/attention.js": "a1fc0d72c665f91b75ec38b4567f9b0747011f548f345b93d5efde1b7f760c16",
    "habitat/deliver.js": "9de00f798807840e9d594c2cbaa726837808d5f21cb93727d753390ed6c23aad",
}


def upgrade_paper(body):
    if body.exists("data/habitat/world.js"):
        return
    # Upgrade compatible scripts as a set. Restarting after an interrupted update
    # is safe because each write is atomic and newly installed files are accepted.
    updates = {}
    for name in [*S4, "habitat/context.js", "habitat/world.js"]:
        path = "data/" + name
        current = body.read(path, DESIGNER) if body.exists(path) else None
        target = (SEED / name).read_bytes()
        if current == target:
            continue
        if (sha256(current) if current is not None else None) != S4.get(name):
            return
        updates[path] = target
    for path, content in updates.items():
        body.write(path, content, DESIGNER)
