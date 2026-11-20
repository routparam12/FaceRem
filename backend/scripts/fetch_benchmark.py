#!/usr/bin/env python3
"""
Downloads and extracts a curated subset of the Labeled Faces in the Wild (LFW) dataset
into backend/tests/data/lfw_benchmark for biometric accuracy calibration.
"""

import argparse
import io
from pathlib import Path
import shutil
import sys
import tarfile
import urllib.request

LFW_URL = "http://vis-www.cs.umass.edu/lfw/lfw.tgz"
DEFAULT_TARGET = Path(__file__).resolve().parents[1] / "tests" / "data" / "lfw_benchmark"


def fetch_lfw_subset(target_dir: Path, min_images: int = 2, max_identities: int = 25) -> None:
    print(f"Target benchmark directory: {target_dir}")
    target_dir.mkdir(parents=True, exist_ok=True)

    print(f"Downloading LFW archive from {LFW_URL}...")
    req = urllib.request.Request(LFW_URL, headers={"User-Agent": "FaceAttend-Benchmark/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            content = resp.read()
    except Exception as exc:
        print(f"Failed to download LFW dataset: {exc}", file=sys.stderr)
        print("Note: Ensure outbound internet access is permitted.", file=sys.stderr)
        return

    print("Extracting identities with >= 2 images...")
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as tar:
        members_by_person: dict[str, list[tarfile.TarInfo]] = {}
        for member in tar.getmembers():
            if not member.isfile() or not member.name.lower().endswith((".jpg", ".jpeg", ".png")):
                continue
            parts = Path(member.name).parts
            if len(parts) >= 2:
                person = parts[-2]
                members_by_person.setdefault(person, []).append(member)

        # Filter to identities with at least min_images
        qualifying = {p: mems for p, mems in members_by_person.items() if len(mems) >= min_images}
        print(f"Found {len(qualifying)} qualifying identities in LFW.")

        selected = list(qualifying.items())[:max_identities]
        extracted_count = 0
        for person, members in selected:
            p_dir = target_dir / person
            p_dir.mkdir(parents=True, exist_ok=True)
            for mem in members:
                f = tar.extractfile(mem)
                if f:
                    out_path = p_dir / Path(mem.name).name
                    out_path.write_bytes(f.read())
                    extracted_count += 1

        print(f"Successfully extracted {extracted_count} images across {len(selected)} identities to {target_dir}")


def main():
    parser = argparse.ArgumentParser(description="Fetch LFW benchmark subset.")
    parser.add_argument("--target-dir", type=Path, default=DEFAULT_TARGET, help="Destination directory")
    parser.add_argument("--max-identities", type=int, default=25, help="Number of identities to extract")
    args = parser.parse_args()

    fetch_lfw_subset(args.target_dir, max_identities=args.max_identities)


if __name__ == "__main__":
    main()
