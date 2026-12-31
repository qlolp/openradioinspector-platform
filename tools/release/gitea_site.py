"""Read the private Gitea HTTPS site from the environment.

The public tree must not embed the live closed-Gitea address. Callers take the
site from ORI_GITEA_SERVER, or from ORI_GITEA_SITE when the server variable is
unset.
"""
from __future__ import annotations

import os

from .gitea_pilot_release import GiteaReleaseError, validate_server_url


def read_gitea_server() -> str:
    raw = (os.environ.get("ORI_GITEA_SERVER") or os.environ.get("ORI_GITEA_SITE") or "").strip()
    if not raw:
        raise GiteaReleaseError(
            "configure the private Gitea HTTPS site via ORI_GITEA_SERVER or ORI_GITEA_SITE"
        )
    return validate_server_url(raw)
