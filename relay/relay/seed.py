"""One-time seeding of the Signal config into EFS.

Runs as a short-lived init container before signal-cli starts. If the EFS
volume already holds an account, it does nothing. Otherwise it downloads the
config tarball that ``scripts/signal-migrate.sh`` uploaded (SSE-KMS), unpacks
it safely, and deletes the upload so the keys live only on encrypted EFS.

Exit codes: 0 = ready (seeded now or before); 1 = no account and nothing to
seed (signal-cli would start without an account, so the task fails visibly).
"""

from __future__ import annotations

import io
import logging
import os
import sys
import tarfile

logger = logging.getLogger("relay.seed")

MAX_SEED_BYTES = 200 * 1024 * 1024


def has_account(target: str) -> bool:
    return os.path.isfile(os.path.join(target, "data", "accounts.json"))


def safe_extract(archive: bytes, target: str) -> int:
    """Extract regular files and directories only, never outside ``target``."""
    root = os.path.realpath(target)
    count = 0
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        members = tar.getmembers()
        for member in members:
            dest = os.path.realpath(os.path.join(root, member.name))
            if not (dest == root or dest.startswith(root + os.sep)):
                raise ValueError("archive entry escapes the target directory")
            if not (member.isfile() or member.isdir()):
                raise ValueError("archive contains links or special files")
        for member in members:
            dest = os.path.join(root, member.name)
            if member.isdir():
                os.makedirs(dest, mode=0o700, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
            source = tar.extractfile(member)
            with open(dest, "wb") as handle:
                handle.write(source.read() if source else b"")
            os.chmod(dest, 0o600)
            count += 1
    return count


def run(s3, bucket: str, key: str, target: str) -> int:
    if has_account(target):
        logger.info("Signal config already present; nothing to seed")
        return 0
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
    except Exception:  # noqa: BLE001
        logger.error("No Signal account on EFS and no seed upload found; run scripts/signal-migrate.sh")
        return 1
    if head.get("ContentLength", 0) > MAX_SEED_BYTES:
        logger.error("Seed upload is unexpectedly large; refusing")
        return 1
    archive = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    files = safe_extract(archive, target)
    if not has_account(target):
        logger.error("Seed upload did not contain data/accounts.json")
        return 1
    s3.delete_object(Bucket=bucket, Key=key)
    logger.info("Seeded %d file(s) into EFS and deleted the upload", files)
    return 0


def main() -> None:
    logging.basicConfig(level="INFO", format="%(levelname)s %(name)s %(message)s")
    import boto3

    sys.exit(
        run(
            boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-west-2")),
            os.environ["SEED_BUCKET"],
            os.environ["SEED_KEY"],
            os.environ.get("SEED_TARGET", "/signal-data"),
        )
    )


if __name__ == "__main__":
    main()
