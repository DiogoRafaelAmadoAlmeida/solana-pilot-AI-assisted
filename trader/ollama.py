"""Constrained local Ollama decisions for already-qualified trade candidates."""
from __future__ import annotations

import ipaddress
import json
import math
from typing import Any
from urllib.parse import urlparse

import httpx


def validate_ollama_url(value: str) -> str:
    value = value.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Ollama URL must be an HTTP(S) URL on this computer.")
    try:
        local = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = parsed.hostname.lower() == "localhost"
    if not local or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Ollama must use a loopback URL (localhost, 127.0.0.1, or ::1), without credentials.")
    return value


class OllamaAdvisor:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def decide(self, config: dict[str, Any], action: str,
                     items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Return decisions keyed by caller-generated IDs. Invalid output raises."""
        if not config.get("ollama_enabled"):
            return {}
        model = str(config.get("ollama_model") or "").strip()
        if not model or len(model) > 120:
            raise RuntimeError("Ollama decision making is enabled, but no model tag is configured.")
        base_url = validate_ollama_url(str(config.get("ollama_base_url") or ""))
        schema = {
            "type": "object", "additionalProperties": False,
            "properties": {"decisions": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "action": {"type": "string", "enum": ["buy", "skip"] if action == "entry" else ["sell", "hold"]},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "reason": {"type": "string", "maxLength": 180},
                }, "required": ["id", "action", "confidence", "reason"],
            }}}, "required": ["decisions"],
        }
        system = (
            "You are a local Solana token momentum trade decision filter. Analyze only the supplied JSON numeric market data. "
            "For entries, approve only a strong, liquid, sustained momentum setup with supportive volume and candle structure; "
            "otherwise skip. For open positions, request sell only when momentum/structure has materially weakened; otherwise hold. "
            "You cannot change position size, identify other tokens, or override hard risk rules. Return one decision for every supplied id."
        )
        payload = {"action": action, "candidates": items}
        try:
            response = await self.http.post(
                f"{base_url}/api/chat",
                json={"model": model, "stream": False, "format": schema, "options": {"temperature": 0},
                      "messages": [{"role": "system", "content": system},
                                   {"role": "user", "content": json.dumps(payload, allow_nan=False)}]},
                timeout=httpx.Timeout(12.0, connect=2.0),
            )
            response.raise_for_status()
            content = response.json()["message"]["content"]
            parsed = json.loads(content)
            decisions = parsed.get("decisions")
            if not isinstance(decisions, list):
                raise ValueError("Ollama response has no decisions array.")
            allowed = {str(item["id"]) for item in items}
            result: dict[str, dict[str, Any]] = {}
            valid_actions = {"buy", "skip"} if action == "entry" else {"sell", "hold"}
            for decision in decisions:
                key = decision.get("id")
                confidence = float(decision.get("confidence"))
                choice = decision.get("action")
                if key not in allowed or key in result or choice not in valid_actions or not math.isfinite(confidence):
                    continue
                if not 0 <= confidence <= 1:
                    continue
                reason = " ".join(str(decision.get("reason", ""))[:180].split())
                result[key] = {"action": choice, "confidence": confidence, "reason": reason}
            if set(result) != allowed:
                raise ValueError("Ollama returned missing or invalid candidate decisions.")
            return result
        except (httpx.HTTPError, KeyError, TypeError, json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError(f"Ollama {action} decision failed ({type(exc).__name__}: {str(exc)[:180]}).") from exc

