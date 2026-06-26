"""Genesys Cloud Platform API client — write a call summary back onto the
conversation as participant attributes, so it surfaces inside Genesys.

OAuth client-credentials grant. Fails soft: if not configured (region/client
id/secret blank) or the API errors, it no-ops and the rest keeps working.

Setup (Genesys Admin → Integrations → OAuth):
  - Grant type: Client Credentials
  - Scopes: conversations (read) + conversation:communication:edit
Region examples: mypurecloud.de, mypurecloud.com, usw2.pure.cloud, mypurecloud.ie
"""

import base64
import logging
import time
from typing import TYPE_CHECKING

import aiohttp

if TYPE_CHECKING:
    from adapter.config import Config

logger = logging.getLogger(__name__)


class GenesysClient:
    def __init__(self, config: "Config") -> None:
        self._c = config
        self.enabled = bool(
            config.genesys_region and config.genesys_client_id and config.genesys_client_secret
        )
        self._token = ""
        self._token_exp = 0.0
        self._log = logger.getChild("Genesys")
        if self.enabled:
            self._log.info("Genesys write-back enabled (region=%s)", config.genesys_region)
        else:
            self._log.info("Genesys write-back disabled (region/client id/secret not set)")

    @property
    def configured(self) -> bool:
        return self.enabled

    def _login_url(self) -> str:
        return f"https://login.{self._c.genesys_region}/oauth/token"

    def _api(self, path: str) -> str:
        return f"https://api.{self._c.genesys_region}{path}"

    async def _get_token(self, http: aiohttp.ClientSession, now: float) -> str | None:
        if self._token and now < self._token_exp - 30:
            return self._token
        cred = f"{self._c.genesys_client_id}:{self._c.genesys_client_secret}".encode()
        headers = {
            "Authorization": "Basic " + base64.b64encode(cred).decode(),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        try:
            async with http.post(self._login_url(), data={"grant_type": "client_credentials"},
                                 headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as r:
                body = await r.json()
                if r.status >= 400:
                    self._log.warning("Genesys token failed: HTTP %d — %s", r.status, str(body)[:200])
                    return None
                self._token = body.get("access_token", "")
                self._token_exp = now + float(body.get("expires_in", 3600))
                return self._token or None
        except Exception as exc:  # noqa: BLE001
            self._log.warning("Genesys token error: %r", exc)
            return None

    async def write_summary(
        self, http: aiohttp.ClientSession, conversation_id: str, summary: dict, now: float,
    ) -> tuple[bool, str]:
        """Set conversation participant attributes with the summary fields.

        Returns (ok, detail). Picks the customer participant (else the first).
        """
        if not self.enabled:
            return False, "genesys not configured"
        token = await self._get_token(http, now)
        if not token:
            return False, "auth failed"
        auth = {"Authorization": f"Bearer {token}"}
        # 1) Find a participant on the conversation to attach attributes to.
        try:
            async with http.get(self._api(f"/api/v2/conversations/{conversation_id}"),
                                 headers=auth, timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status >= 400:
                    detail = (await r.text())[:200]
                    self._log.warning("Genesys get conversation failed: %d — %s", r.status, detail)
                    return False, f"get conversation {r.status}"
                conv = await r.json()
        except Exception as exc:  # noqa: BLE001
            return False, f"get conversation error: {exc!r}"

        parts = conv.get("participants", []) or []
        part = next((p for p in parts if (p.get("purpose") or "").lower() == "customer"), None) \
            or (parts[0] if parts else None)
        if not part:
            return False, "no participant"
        pid = part.get("id")

        # 2) Write attributes (string values only).
        attrs = {
            "elSummaryHeadline": str(summary.get("headline", ""))[:250],
            "elSummary": str(summary.get("summary", ""))[:1000],
            "elSentiment": str(summary.get("sentiment", "")),
            "elDisposition": str(summary.get("disposition", "")),
            "elNextSteps": str(summary.get("next_steps", ""))[:500],
        }
        try:
            async with http.patch(
                self._api(f"/api/v2/conversations/{conversation_id}/participants/{pid}/attributes"),
                headers={**auth, "Content-Type": "application/json"},
                json={"attributes": attrs}, timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                if r.status >= 400:
                    detail = (await r.text())[:200]
                    self._log.warning("Genesys set attributes failed: %d — %s", r.status, detail)
                    return False, f"set attributes {r.status}"
        except Exception as exc:  # noqa: BLE001
            return False, f"set attributes error: {exc!r}"
        self._log.info("Genesys summary written", extra={"conversation_id": conversation_id, "participant": pid})
        return True, "ok"
