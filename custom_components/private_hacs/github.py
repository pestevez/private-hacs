"""GitHub API client for Private HACS."""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import aiohttp

from .const import GITHUB_API_BASE, USER_AGENT

_LOGGER = logging.getLogger(__name__)


class GitHubError(Exception):
    """Raised on any GitHub API failure."""


class GitHubAuthError(GitHubError):
    """Raised on 401/403 from GitHub."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class GitHubNotFoundError(GitHubError):
    """Raised on 404 (or 422 'no commit found') from GitHub."""


class GitHubRateLimitError(GitHubError):
    """Raised when the API rate limit is exhausted."""


class GitHubClient:
    """Thin authenticated wrapper around the GitHub REST API."""

    def __init__(self, session: aiohttp.ClientSession, token: str) -> None:
        self._session = session
        self._token = token

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }

    @staticmethod
    def _raise_for_status(resp: aiohttp.ClientResponse, url: str) -> None:
        if resp.status == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
            raise GitHubRateLimitError(f"GitHub rate limit exhausted ({url})")
        if resp.status in (401, 403):
            raise GitHubAuthError(f"Auth failed ({resp.status}) for {url}", resp.status)
        if resp.status in (404, 422):
            raise GitHubNotFoundError(f"Not found: {url}")
        if resp.status >= 400:
            raise GitHubError(f"GitHub error {resp.status} for {url}")

    async def _get_json(self, url: str) -> Any:
        try:
            async with self._session.get(url, headers=self._headers) as resp:
                self._raise_for_status(resp, url)
                return await resp.json()
        except aiohttp.ClientError as err:
            raise GitHubError(f"Connection error for {url}: {err}") from err

    async def verify_token(self) -> dict[str, Any]:
        """Confirm the token works and return /user payload."""
        return await self._get_json(f"{GITHUB_API_BASE}/user")

    async def get_repo(self, full_name: str) -> dict[str, Any]:
        return await self._get_json(f"{GITHUB_API_BASE}/repos/{full_name}")

    async def get_latest_release(self, full_name: str) -> dict[str, Any] | None:
        try:
            return await self._get_json(
                f"{GITHUB_API_BASE}/repos/{full_name}/releases/latest"
            )
        except GitHubNotFoundError:
            return None

    async def get_commit_sha(self, full_name: str, ref: str) -> str | None:
        """Resolve any ref (branch, tag, SHA) to a full commit SHA."""
        try:
            data = await self._get_json(
                f"{GITHUB_API_BASE}/repos/{full_name}/commits/{quote(ref, safe='')}"
            )
        except GitHubNotFoundError:
            return None
        return data.get("sha")

    async def get_file_text(self, full_name: str, path: str, ref: str) -> str | None:
        """Return a file's raw content at `ref`, or None if it doesn't exist."""
        url = (
            f"{GITHUB_API_BASE}/repos/{full_name}/contents/{quote(path)}"
            f"?ref={quote(ref, safe='')}"
        )
        headers = {**self._headers, "Accept": "application/vnd.github.raw+json"}
        try:
            async with self._session.get(url, headers=headers) as resp:
                self._raise_for_status(resp, url)
                return await resp.text()
        except GitHubNotFoundError:
            return None
        except aiohttp.ClientError as err:
            raise GitHubError(f"Connection error for {url}: {err}") from err

    async def compare(self, full_name: str, base: str, head: str) -> dict[str, Any]:
        """Return the compare payload (commits between base and head)."""
        return await self._get_json(
            f"{GITHUB_API_BASE}/repos/{full_name}/compare/"
            f"{quote(base, safe='')}...{quote(head, safe='')}"
        )

    async def download_tarball(self, full_name: str, ref: str) -> bytes:
        """Download a gzipped tarball for the given ref."""
        url = f"{GITHUB_API_BASE}/repos/{full_name}/tarball/{quote(ref, safe='')}"
        try:
            async with self._session.get(
                url, headers=self._headers, allow_redirects=True
            ) as resp:
                self._raise_for_status(resp, url)
                return await resp.read()
        except aiohttp.ClientError as err:
            raise GitHubError(f"Tarball download failed: {err}") from err
