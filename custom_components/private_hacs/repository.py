"""Repository data model."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .const import REF_TYPE_BRANCH, REF_TYPE_COMMIT, REF_TYPE_RELEASE


@dataclass
class Repository:
    """A tracked GitHub repository providing a custom integration."""

    full_name: str
    ref_type: str = REF_TYPE_RELEASE
    ref: str | None = None
    integration_name: str | None = None
    installed_version: str | None = None
    installed_sha: str | None = None
    # "version" from the installed integration's manifest.json
    installed_manifest_version: str | None = None

    @property
    def owner(self) -> str:
        return self.full_name.split("/", 1)[0]

    @property
    def display_version(self) -> str | None:
        """Human-readable installed version, e.g. '0.3.4 (f911ad7)'."""
        if self.ref_type in (REF_TYPE_BRANCH, REF_TYPE_COMMIT):
            if not self.installed_sha:
                return self.installed_version
            return format_version(self.installed_manifest_version, self.installed_sha)
        return self.installed_version

    @property
    def key(self) -> str:
        return self.full_name.lower()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Repository:
        allowed = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in allowed})


def format_version(manifest_version: str | None, sha: str | None) -> str | None:
    """'0.3.4 (a3be64b)', or just the short SHA if no manifest version."""
    short = sha[:7] if sha else None
    if manifest_version and short:
        return f"{manifest_version} ({short})"
    return manifest_version or short
