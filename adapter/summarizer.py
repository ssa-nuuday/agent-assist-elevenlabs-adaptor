"""Call-summary generation via Azure OpenAI (GPT) on Azure AI Foundry.

Produces a short, professional agent-facing summary of a call:
  - on an agent transfer / mid-call context change, and
  - when the call disconnects.

Fails soft: if Foundry isn't configured or the call errors, the rest of the
pipeline keeps working and a clear notice is returned instead of a summary.

Uses the Azure OpenAI chat-completions API. Configure with:
  AZURE_FOUNDRY_ENDPOINT  = https://<res>.services.ai.azure.com/openai/deployments/<deployment>/chat/completions
  AZURE_FOUNDRY_MODEL     = <deployment name>  (e.g. gpt-5.4)
  AZURE_FOUNDRY_API_VERSION = 2024-12-01-preview
  AZURE_FOUNDRY_API_KEY   = <resource key>
"""

import json as _json
import logging
from typing import TYPE_CHECKING

import aiohttp

if TYPE_CHECKING:
    from adapter.config import Config

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "You are a contact-center assistant. Read the call transcript (labelled by "
    "speaker: 'Caller' is the customer, 'Agent/IVR' is the agent or automated "
    "system) and produce a structured summary for the next agent.\n"
    "Respond with ONLY a JSON object (no markdown, no code fences) with EXACTLY "
    "these keys:\n"
    "{\n"
    '  "headline": "<= 8 words: the single most important takeaway",\n'
    '  "sentiment": "Positive" | "Neutral" | "Negative",\n'
    '  "disposition": "short outcome code, one of: Resolved, Escalated, '
    "Info provided, Callback required, No resolution, Abandoned, Transferred\",\n"
    '  "summary": "1-2 plain sentences",\n'
    '  "customer_intent": "what the customer wants, one line",\n'
    '  "key_points": ["short bullet", "short bullet"],\n'
    '  "next_steps": "what remains / recommended action, one line"\n'
    "}\n"
    "Base everything strictly on the transcript — do not invent details. If the "
    "transcript is too short or unclear, use sentiment 'Neutral', disposition "
    "'No resolution', and say so briefly in summary."
)

_NOT_CONFIGURED = (
    "Summary unavailable — Azure AI Foundry is not configured yet. "
    "Add AZURE_FOUNDRY_ENDPOINT and AZURE_FOUNDRY_API_KEY to enable AI call summaries."
)


def _fallback(summary_text: str) -> dict:
    return {
        "headline": "Call summary",
        "sentiment": "Neutral",
        "disposition": "",
        "summary": summary_text,
        "customer_intent": "",
        "key_points": [],
        "next_steps": "",
    }


class Summarizer:
    """Thin async client around an Azure OpenAI (GPT) chat-completions deployment."""

    def __init__(self, config: "Config") -> None:
        self._c = config
        self.enabled = bool(config.azure_foundry_endpoint and config.azure_foundry_api_key)
        self._log = logger.getChild("Summarizer")
        if self.enabled:
            self._log.info("Summarizer enabled (Azure OpenAI / %s)", config.azure_foundry_model)
        else:
            self._log.info("Summarizer disabled (Azure Foundry endpoint/key not set)")

    @property
    def configured(self) -> bool:
        return self.enabled

    def _url(self) -> str:
        url = self._c.azure_foundry_endpoint.strip()
        if self._c.azure_foundry_api_version and "api-version=" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}api-version={self._c.azure_foundry_api_version}"
        return url

    def _request(self, user_content: str) -> tuple[dict, dict]:
        key = self._c.azure_foundry_api_key
        headers = {
            "api-key": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self._c.azure_foundry_model,
            # Azure GPT (incl. GPT-5) require max_completion_tokens, not max_tokens.
            "max_completion_tokens": 500,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        }
        return headers, payload

    async def summarize(
        self,
        http: aiohttp.ClientSession,
        lines: list[tuple[str, str]],
        reason: str,
    ) -> dict | None:
        """Summarise the transcript. `lines` is [(speaker, text), ...].

        Returns a structured dict (headline/sentiment/disposition/summary/
        customer_intent/key_points/next_steps), a not-configured notice dict, or
        None when there is nothing to summarise.
        """
        transcript = "\n".join(
            f"{(spk or 'Speaker')}: {txt.strip()}" for spk, txt in lines if txt and txt.strip()
        )
        if not transcript.strip():
            return None
        if not self.enabled:
            return {**_fallback(_NOT_CONFIGURED), "headline": "Summary unavailable",
                    "sentiment": "", "disposition": ""}

        headers, payload = self._request(
            f"Reason for summary: {reason}\n\nTranscript:\n{transcript}")
        try:
            async with http.post(
                self._url(), json=payload, headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    self._log.warning("Foundry summary failed: HTTP %d — %s",
                                      resp.status, body[:300])
                    return None
                data = _json.loads(body)
        except Exception as exc:  # noqa: BLE001
            self._log.warning("Foundry summary request error: %r", exc)
            return None

        text = _extract_text(data)
        if not text:
            self._log.warning("Foundry summary: could not parse response: %s", str(data)[:200])
            return None
        return _parse_structured(text)


_ALLOWED = ("headline", "sentiment", "disposition", "summary",
            "customer_intent", "key_points", "next_steps")


def _parse_structured(text: str) -> dict:
    """Parse the model's JSON summary; tolerate code fences and stray prose."""
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw[4:] if raw.lower().startswith("json") else raw
    # Grab the outermost {...} if the model added any surrounding text.
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        raw = raw[start:end + 1]
    try:
        obj = _json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("not an object")
    except Exception:  # noqa: BLE001
        return _fallback(text.strip())
    out = _fallback("")
    for k in _ALLOWED:
        if k in obj and obj[k] is not None:
            out[k] = obj[k]
    if isinstance(out.get("key_points"), str):
        out["key_points"] = [out["key_points"]]
    if not out.get("summary"):
        out["summary"] = text.strip()
    return out


def _extract_text(data: dict) -> str | None:
    """Parse the assistant text from an Azure OpenAI chat-completions response."""
    try:
        msg = data["choices"][0]["message"]["content"]
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
        if isinstance(msg, list):  # content parts
            joined = "".join(p.get("text", "") for p in msg if isinstance(p, dict))
            if joined.strip():
                return joined.strip()
    except (KeyError, IndexError, TypeError):
        pass
    return None
