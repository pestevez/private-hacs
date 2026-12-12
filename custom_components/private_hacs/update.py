"""Update entities: one per tracked repo, shown under Settings → Updates."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    REF_TYPE_BRANCH,
    REF_TYPE_COMMIT,
    REF_TYPE_RELEASE,
    SIGNAL_REPOS_CHANGED,
)
from .coordinator import LatestInfo, PrivateHacsCoordinator
from .github import GitHubError
from .manager import PrivateHacsManager
from .repository import Repository

_LOGGER = logging.getLogger(__name__)

MAX_COMMITS_IN_NOTES = 30


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: PrivateHacsCoordinator = data["coordinator"]
    manager: PrivateHacsManager = data["manager"]
    known: set[str] = set()

    @callback
    def _sync_entities() -> None:
        """Add entities for new repos, drop devices of removed repos."""
        current = {r.key for r in manager.store.all()}

        new_keys = current - known
        if new_keys:
            known.update(new_keys)
            async_add_entities(
                PrivateHacsUpdateEntity(coordinator, manager, key)
                for key in sorted(new_keys)
            )

        dev_reg = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
            keys = {i[1] for i in device.identifiers if i[0] == DOMAIN}
            if keys and not keys & current:
                known.difference_update(keys)
                dev_reg.async_remove_device(device.id)

    _sync_entities()
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_REPOS_CHANGED, _sync_entities)
    )


class PrivateHacsUpdateEntity(
    CoordinatorEntity[PrivateHacsCoordinator], UpdateEntity
):
    """Update entity for one private repository."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(
        self,
        coordinator: PrivateHacsCoordinator,
        manager: PrivateHacsManager,
        repo_key: str,
    ) -> None:
        super().__init__(coordinator)
        self._manager = manager
        self.repo_key = repo_key
        repo = manager.store.get(repo_key)
        full_name = repo.full_name if repo else repo_key

        self._attr_unique_id = f"{DOMAIN}_{repo_key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, repo_key)},
            name=full_name,
            manufacturer="GitHub",
            model=f"Private HACS ({repo.ref_type if repo else '?'})",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=f"https://github.com/{full_name}",
        )
        self._attr_in_progress = False

    # --- helpers ------------------------------------------------------------

    @property
    def _repo(self) -> Repository | None:
        return self._manager.store.get(self.repo_key)

    @property
    def _latest(self) -> LatestInfo | None:
        return (self.coordinator.data or {}).get(self.repo_key)

    # --- state --------------------------------------------------------------

    @property
    def available(self) -> bool:
        return super().available and self._repo is not None

    @property
    def title(self) -> str | None:
        repo = self._repo
        if not repo:
            return None
        return repo.integration_name or repo.full_name

    @property
    def installed_version(self) -> str | None:
        repo = self._repo
        return repo.display_version if repo else None

    @property
    def entity_picture(self) -> str | None:
        repo = self._repo
        return f"https://github.com/{repo.owner}.png?size=96" if repo else None

    @property
    def latest_version(self) -> str | None:
        latest = self._latest
        if latest and latest.version:
            return latest.version
        # No info yet (e.g. GitHub unreachable): don't claim an update.
        return self.installed_version

    @property
    def release_url(self) -> str | None:
        repo, latest = self._repo, self._latest
        if not repo or not latest:
            return None
        if (
            repo.ref_type == REF_TYPE_BRANCH
            and repo.installed_sha
            and latest.sha
            and repo.installed_sha != latest.sha
        ):
            return (
                f"https://github.com/{repo.full_name}/compare/"
                f"{repo.installed_sha[:7]}...{latest.sha[:7]}"
            )
        return latest.release_url

    @property
    def release_summary(self) -> str | None:
        latest = self._latest
        if not latest or not latest.title:
            return None
        return latest.title[:255]

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        repo, latest = self._repo, self._latest
        if repo and repo.ref_type in (REF_TYPE_BRANCH, REF_TYPE_COMMIT):
            # Decide by commit, not by the manifest version (which often
            # isn't bumped for every commit).
            if repo.installed_sha and latest and latest.sha:
                return repo.installed_sha != latest.sha
            return latest_version != installed_version
        if repo and repo.ref_type == REF_TYPE_RELEASE:
            try:
                return super().version_is_newer(latest_version, installed_version)
            except Exception:  # noqa: BLE001 - non-semver tags
                return latest_version != installed_version
        # SHAs / tag names have no ordering – any difference is an update.
        return latest_version != installed_version

    # --- actions ------------------------------------------------------------

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        repo = self._repo
        if not repo:
            return
        self._attr_in_progress = True
        self.async_write_ha_state()
        try:
            await self._manager.install_or_update(repo.full_name)
        finally:
            self._attr_in_progress = False
            self.async_write_ha_state()

    async def async_release_notes(self) -> str | None:
        repo, latest = self._repo, self._latest
        if not repo or not latest:
            return None

        if repo.ref_type == REF_TYPE_RELEASE:
            return latest.release_notes

        if (
            repo.ref_type == REF_TYPE_BRANCH
            and repo.installed_sha
            and latest.sha
            and repo.installed_sha != latest.sha
        ):
            try:
                data = await self.coordinator.client.compare(
                    repo.full_name, repo.installed_sha, latest.sha
                )
            except GitHubError as err:
                _LOGGER.debug("Compare failed for %s: %s", repo.full_name, err)
                return None
            commits = data.get("commits") or []
            lines = [
                f"**{len(commits)} new commit(s) on `{repo.ref}`:**",
                "",
            ]
            for c in commits[-MAX_COMMITS_IN_NOTES:][::-1]:
                msg = (c.get("commit", {}).get("message") or "").splitlines()
                lines.append(f"- `{c.get('sha', '')[:7]}` {msg[0] if msg else ''}")
            if len(commits) > MAX_COMMITS_IN_NOTES:
                lines.append(f"- … and {len(commits) - MAX_COMMITS_IN_NOTES} more")
            return "\n".join(lines)

        return None
