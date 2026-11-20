#!/usr/bin/env python3
"""
Migrate Snapshots Utility
-------------------------
Scans local photo storage (avatars and scan snapshots) for plaintext / unencrypted files.
In default dry-run mode, reports plaintext files, counts, and sizes without modifying disk.
With --apply, encrypts plaintext files at rest with AES-authenticated encryption, or
purges them if --purge-plaintext is set.

Usage:
    python backend/scripts/migrate_snapshots.py
    python backend/scripts/migrate_snapshots.py --apply
    python backend/scripts/migrate_snapshots.py --apply --purge-plaintext
    python backend/scripts/migrate_snapshots.py --apply --purge-all-scans
"""

import argparse
import os
from pathlib import Path
import sys

# Ensure backend directory is in python path
backend_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(backend_dir))

from app.security import _storage_fernet, encrypt_storage_bytes  # noqa: E402


def is_fernet_encrypted(data: bytes) -> bool:
    """Checks whether bytes are valid Fernet ciphertext encrypted with storage key."""
    if not data.startswith(b"gAAAAA"):
        return False
    try:
        _storage_fernet().decrypt(data)
        return True
    except Exception:
        return False


def format_bytes(num_bytes: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if abs(num_bytes) < 1024.0:
            return f"{num_bytes:3.1f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} TB"


def migrate_snapshots(
    storage_dir: Path,
    apply: bool = False,
    purge_plaintext: bool = False,
    purge_all_scans: bool = False,
) -> int:
    mode_str = "APPLY" if apply else "DRY-RUN (No changes will be written)"
    print("=" * 70)
    print(f"FaceAttend Snapshot Encryption & Migration Tool [{mode_str}]")
    print(f"Storage Directory: {storage_dir}")
    print(f"Purge Plaintext:   {purge_plaintext}")
    print(f"Purge All Scans:   {purge_all_scans}")
    print("=" * 70)

    if not storage_dir.exists():
        print(f"Storage directory does not exist: {storage_dir}")
        return 0

    total_scanned = 0
    total_plaintext_files = 0
    total_plaintext_bytes = 0
    total_encrypted_files = 0
    total_purged_files = 0
    total_purged_bytes = 0

    for root, _, files in os.walk(storage_dir):
        for fname in files:
            if not fname.lower().endswith((".jpg", ".jpeg", ".png")):
                continue

            file_path = Path(root) / fname
            total_scanned += 1
            file_size = file_path.stat().st_size
            is_scan = "scans" in file_path.parts

            with open(file_path, "rb") as f:
                content = f.read()

            already_encrypted = is_fernet_encrypted(content)

            # Check if whole scan purge requested
            if is_scan and purge_all_scans:
                action = "PURGED" if apply else "WOULD PURGE"
                print(f"[{action}] (Scan Purge) {file_path.relative_to(storage_dir)} ({format_bytes(file_size)})")
                if apply:
                    file_path.unlink()
                total_purged_files += 1
                total_purged_bytes += file_size
                continue

            if already_encrypted:
                continue

            # File is plaintext
            total_plaintext_files += 1
            total_plaintext_bytes += file_size

            if purge_plaintext:
                action = "PURGED" if apply else "WOULD PURGE"
                print(f"[{action}] (Plaintext) {file_path.relative_to(storage_dir)} ({format_bytes(file_size)})")
                if apply:
                    file_path.unlink()
                total_purged_files += 1
                total_purged_bytes += file_size
            else:
                action = "ENCRYPTED" if apply else "WOULD ENCRYPT"
                print(f"[{action}] {file_path.relative_to(storage_dir)} ({format_bytes(file_size)})")
                if apply:
                    encrypted_data = encrypt_storage_bytes(content)
                    with open(file_path, "wb") as f:
                        f.write(encrypted_data)
                total_encrypted_files += 1

    print("\n" + "-" * 70)
    print("Migration Summary:")
    print(f"  Total image files scanned:    {total_scanned}")
    print(f"  Plaintext files detected:     {total_plaintext_files} ({format_bytes(total_plaintext_bytes)})")
    if purge_plaintext or purge_all_scans:
        print(f"  Files purged:                 {total_purged_files} ({format_bytes(total_purged_bytes)})")
    if not purge_plaintext:
        print(f"  Files encrypted:              {total_encrypted_files}")
    print("-" * 70)

    if not apply and (total_plaintext_files > 0 or (purge_all_scans and total_purged_files > 0)):
        print("\nTo apply these modifications to disk, rerun with --apply.")

    return 0


def main():
    parser = argparse.ArgumentParser(description="Audit, encrypt, or purge stored face snapshots.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute encryption/purge actions. Default is dry-run mode.",
    )
    parser.add_argument(
        "--purge-plaintext",
        action="store_true",
        help="Purge unencrypted images instead of encrypting them.",
    )
    parser.add_argument(
        "--purge-all-scans",
        action="store_true",
        help="Purge all attendance scan photos under storage/scans.",
    )
    parser.add_argument(
        "--storage-dir",
        type=Path,
        default=backend_dir / "storage",
        help="Path to storage directory (default: backend/storage).",
    )

    args = parser.parse_args()
    return migrate_snapshots(
        storage_dir=args.storage_dir,
        apply=args.apply,
        purge_plaintext=args.purge_plaintext,
        purge_all_scans=args.purge_all_scans,
    )


if __name__ == "__main__":
    sys.exit(main())
