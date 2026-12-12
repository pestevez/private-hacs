"""Polls GitHub for the latest available version of every tracked repo."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    DOMAIN,
    REF_TYPE_BRANCH,
    REF_TYPE_COMMIT,
    REF_TYPE_RELEASE,
    REF_TYPE_TAG,
    UPDATE_INTERVAL,
)
from .github import GitHubAuthError, GitHubClient, GitHubError
from .installer import parse_manifest_version, read_manifest_version
from .repository import Repository, format_version
from .store import RepositoryStore

_LOGGER = logging.getLogger(__name__)


@dataclass
class LatestInfo:
    """What GitHub currently offers for one repo."""

    version: str | None
    sha: str | None = None
    title: str | None = None
    release_url: str | None = None
    release_notes: str | None = None


class PrivateHacsCoordinator(DataUpdateCoordinator[dict[str, LatestInfo]]):
    """One coordinator for all tracked repos (data keyed by Repository.key)."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: GitHubClient,
        store: RepositoryStore,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.store = store
        # (full_name, sha) -> manifest version; a commit never changes
        self._manifest_cache: dict[tuple[str, str], str | None] = {}

    async def _async_update_data(self) -> dict[str, LatestInfo]:
        result: dict[str, LatestInfo] = {}
        previous = self.data or {}
        await self._backfill_installed_manifest_versions()
        for repo in self.store.all():
            try:
                result[repo.key] = await self._fetch_latest(repo)
            except GitHubAuthError as err:
                if err.status == 401:
                    raise ConfigEntryAuthFailed("GitHub token rejected") from err
                _LOGGER.warning("No access to %s: %s", repo.full_name, err)
            except GitHubError as err:
                _LOGGER.warning(
                    "Could not check %s for updates: %s", repo.full_name, err
                )
                if repo.key in previous:
                    result[repo.key] = previous[repo.key]
        return result

    async def _backfill_installed_manifest_versions(self) -> None:
        """Installs from v0.2.0 didn't record the manifest version yet."""
        changed = False
        cc_dir = Path(self.hass.config.path("custom_components"))
        for repo in self.store.all():
            if repo.installed_sha and repo.integration_name and not repo.installed_manifest_version:
                version = await self.hass.async_add_executor_job(
                    read_manifest_version, cc_dir, repo.integration_name
                )
                if version:
                    repo.installed_manifest_version = version
                    changed = True
        if changed:
            await self.store.async_save()

    async def _manifest_version_at(self, repo: Repository, sha: str) -> str | None:
        if not repo.integration_name:
            return None
        key = (repo.full_name, sha)
        if key not in self._manifest_cache:
            text = await self.client.get_file_text(
                repo.full_name,
                f"custom_components/{repo.integration_name}/manifest.json",
                sha,
            )
            self._manifest_cache[key] = parse_manifest_version(text)
        return self._manifest_cache[key]

    async def _fetch_latest(self, repo: Repository) -> LatestInfo:
        full = repo.full_name
        web = f"https://github.com/{full}"

        if repo.ref_type == REF_TYPE_RELEASE:
            release = await self.client.get_latest_release(full)
            if not release:
                return LatestInfo(version=None)
            tag = release.get("tag_name")
            return LatestInfo(
                version=tag,
                title=release.get("name") or tag,
                release_url=release.get("html_url") or f"{web}/releases",
                release_notes=release.get("body") or None,
            )

        if repo.ref_type == REF_TYPE_BRANCH and repo.ref:
            sha = await self.client.get_commit_sha(full, repo.ref)
            if not sha:
                return LatestInfo(version=None)
            version = format_version(await self._manifest_version_at(repo, sha), sha)
            return LatestInfo(
                version=version,
                sha=sha,
                title=f"{repo.ref} @ {version}",
                release_url=f"{web}/commits/{repo.ref}",
            )

        # Pinned refs: the "latest" version is simply the pinned one.
        if repo.ref_type == REF_TYPE_TAG and repo.ref:
            return LatestInfo(
                version=repo.ref,
                title=repo.ref,
                release_url=f"{web}/tree/{repo.ref}",
            )
        if repo.ref_type == REF_TYPE_COMMIT and repo.ref:
            sha = repo.installed_sha or repo.ref
            version = format_version(await self._manifest_version_at(repo, sha), sha)
            return LatestInfo(
                version=version,
                sha=repo.ref,
                title=version,
                release_url=f"{web}/commit/{repo.ref}",
            )
        return LatestInfo(version=None)
