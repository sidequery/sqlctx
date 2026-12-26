#!/usr/bin/env python3
"""Build the single-source React UI distribution used by skills and runtimes."""

from __future__ import annotations

import argparse
import filecmp
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEBAPP = ROOT / "webapp"
ENTRY = WEBAPP / "src" / "ui.ts"
STATIC_ENTRY = WEBAPP / "src" / "static-api.tsx"
DEST = ROOT / "plugins" / "sqlctx" / "skills" / "webapp-builder" / "assets" / "ui-dist"


def _local_tailwindcss() -> Path:
    bin_dir = WEBAPP / "node_modules" / ".bin"
    candidate = bin_dir / ("tailwindcss.cmd" if os.name == "nt" else "tailwindcss")
    if not candidate.is_file():
        raise FileNotFoundError(
            f"Local tailwindcss binary not found at {candidate}; run 'bun install --frozen-lockfile' in webapp/"
        )
    return candidate


def build(target: Path) -> None:
    if not (WEBAPP / "node_modules").exists():
        subprocess.run(["bun", "install", "--frozen-lockfile"], cwd=WEBAPP, check=True)

    target.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "bun",
            "build",
            str(ENTRY),
            "--target=browser",
            "--format=esm",
            '--define=process.env.NODE_ENV="production"',
            "--external=react",
            "--external=react-dom",
            f"--outfile={target / 'sqlctx-ui.js'}",
        ],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [
            "bun",
            "build",
            str(STATIC_ENTRY),
            "--target=browser",
            "--format=esm",
            '--define=process.env.NODE_ENV="production"',
            f"--outfile={target / 'sqlctx-ui-static.js'}",
        ],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [
            str(_local_tailwindcss()),
            "-c",
            str(WEBAPP / "tailwind.config.ts"),
            "-i",
            str(WEBAPP / "src" / "index.css"),
            "-o",
            str(target / "sqlctx-ui.css"),
            "--minify",
        ],
        cwd=WEBAPP,
        check=True,
    )


def matches(left: Path, right: Path) -> bool:
    names = {path.name for path in left.iterdir()} | {path.name for path in right.iterdir()}
    return all(
        (left / name).is_file() and (right / name).is_file() and filecmp.cmp(left / name, right / name, shallow=False)
        for name in names
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        with tempfile.TemporaryDirectory(prefix="sqlctx-ui-") as directory:
            candidate = Path(directory)
            build(candidate)
            if not DEST.exists() or not matches(candidate, DEST):
                print("UI distribution is out of sync")
                return 1
        print("UI distribution is in sync")
        return 0
    if DEST.exists():
        shutil.rmtree(DEST)
    build(DEST)
    print(f"Built canonical UI distribution -> {DEST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
