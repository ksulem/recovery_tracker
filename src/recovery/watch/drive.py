"""One file on Google Drive, read as a service account.

The owner shares the folder Health Connect exports into with the service
account (read-only), so this account can see that folder and nothing else on
the Drive. Two requests per check: the file's ``modifiedTime`` (cheap, to see
whether a new export arrived) and, only then, its content.

No Google SDK: a signed JWT is exchanged for an access token and the file is
fetched over plain HTTPS with aiohttp, which the bot already ships.
"""

import base64
import binascii
import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp

FILES_URL = "https://www.googleapis.com/drive/v3/files"
DEFAULT_TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"
CHUNK = 64 * 1024


class DriveError(Exception):
    """``reason``: 'credentials' (the key is unusable), 'access' (the file is
    not shared with the account or doesn't exist) or 'unavailable'."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class ServiceAccount:
    client_email: str
    private_key: str
    token_uri: str

    @classmethod
    def from_b64(cls, value: str) -> "ServiceAccount":
        """From the JSON key file, base64-encoded (how it is kept in the environment)."""
        try:
            info = json.loads(base64.b64decode(value, validate=True))
            return cls(
                client_email=str(info["client_email"]),
                private_key=str(info["private_key"]),
                token_uri=str(info.get("token_uri") or DEFAULT_TOKEN_URL),
            )
        except (binascii.Error, ValueError, KeyError, TypeError) as exc:
            raise DriveError("credentials", "the key is not a base64-encoded JSON key") from exc


class DriveFile:
    def __init__(
        self,
        credentials_b64: str,
        file_id: str,
        *,
        files_url: str = FILES_URL,
        token_url: str | None = None,
        timeout_seconds: float = 120,
    ) -> None:
        self._credentials_b64 = credentials_b64
        self._file_id = file_id
        self._files_url = files_url
        self._token_url = token_url
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._token: tuple[str, float] | None = None  # (access token, good until)

    def _assertion(self, account: ServiceAccount, token_url: str) -> str:
        # Imported here: the crypto library is only needed a few times a day.
        import jwt

        now = int(time.time())
        claims = {
            "iss": account.client_email,
            "scope": SCOPE,
            "aud": token_url,
            "iat": now,
            "exp": now + 3600,
        }
        try:
            return jwt.encode(claims, account.private_key, algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError) as exc:
            raise DriveError("credentials", "the private key cannot sign") from exc

    async def _access_token(self, http: aiohttp.ClientSession) -> str:
        if self._token is not None and self._token[1] > time.monotonic():
            return self._token[0]
        account = ServiceAccount.from_b64(self._credentials_b64)
        token_url = self._token_url or account.token_uri
        body = {"grant_type": GRANT_TYPE, "assertion": self._assertion(account, token_url)}
        async with http.post(token_url, data=body) as response:
            if response.status in (400, 401, 403):
                raise DriveError("credentials", f"token request refused ({response.status})")
            if response.status != 200:
                raise DriveError("unavailable", f"token request failed ({response.status})")
            payload = await response.json()
        token = str(payload["access_token"])
        self._token = (token, time.monotonic() + max(0, int(payload.get("expires_in", 0)) - 60))
        return token

    async def _get(self, http: aiohttp.ClientSession, params: dict[str, str]) -> Any:
        headers = {"Authorization": f"Bearer {await self._access_token(http)}"}
        return http.get(f"{self._files_url}/{self._file_id}", params=params, headers=headers)

    @staticmethod
    def _check(response: aiohttp.ClientResponse) -> None:
        if response.status in (401, 403, 404):
            # A file that isn't shared with the account answers 404, not 403.
            raise DriveError("access", f"Drive answered {response.status}")
        if response.status != 200:
            raise DriveError("unavailable", f"Drive answered {response.status}")

    async def modified(self) -> datetime:
        """When the file last changed — a new export has a new time."""
        try:
            async with (
                aiohttp.ClientSession(timeout=self._timeout) as http,
                await self._get(http, {"fields": "modifiedTime"}) as response,
            ):
                self._check(response)
                payload = await response.json()
            return datetime.fromisoformat(str(payload["modifiedTime"]).replace("Z", "+00:00"))
        except (aiohttp.ClientError, TimeoutError, KeyError, ValueError) as exc:
            raise DriveError("unavailable", type(exc).__name__) from exc

    async def download(self, dest: Path) -> None:
        """Stream the file to ``dest``; it is never held in memory."""
        try:
            async with (
                aiohttp.ClientSession(timeout=self._timeout) as http,
                await self._get(http, {"alt": "media"}) as response,
            ):
                self._check(response)
                with dest.open("wb") as out:
                    async for chunk in response.content.iter_chunked(CHUNK):
                        out.write(chunk)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise DriveError("unavailable", type(exc).__name__) from exc
