"""Bind a finished private publication to the immutable inventory copied to the public repository."""
import json
import os
from pathlib import Path

from .release_artifacts import require, sha
from .repository_settings import REPOSITORY


def receipt_bytes(release_id, tag, revision, sums):
    require(type(release_id) is int and release_id > 0 and sha(revision, 40) and sha(sums),
            "invalid private publication receipt")
    record = dict(repository=REPOSITORY, release_id=release_id, tag=tag,
                  source_revision=revision, checksums_sha256=sums)
    return (json.dumps(record, sort_keys=True) + "\n").encode("ascii")


def record_publication(release, tag, revision, sums):
    target = os.environ.get("ORI_PUBLICATION_RECEIPT")
    if target:
        with Path(target).open("xb") as stream:
            stream.write(receipt_bytes(release["id"], tag, revision, sums))
