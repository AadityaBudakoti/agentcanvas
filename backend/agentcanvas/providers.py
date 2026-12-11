"""Provider registry, prices, credential broker and live model discovery.

v1 decisions:
* Backends = local Ollama + Anthropic API + Gemini API, all with API keys / local daemon.
  OAuth CLI backends (claude/gemini CLIs on a consumer subscription) are removed: they
  could not run in the sandbox as specified, needed open internet, and Anthropic's terms
  bar consumer-plan OAuth in third-party tools.
* Model ids are discovered live; prices come from config/providers.yaml.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
import yaml

from .redact import redactor

log = logging.getLogger("agentcanvas.providers")
KEYRING_SERVICE = "AgentCanvas"


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    kind: str          # "ollama" | "anthropic" | "gemini"
    paid: bool
    env: str | None = None
    keyring: str | None = None


@dataclass(frozen=True)
class Price:
    input: float
    output: float


class Registry:
    def __init__(self, path: Path):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        self.providers: dict[str, ProviderSpec] = {
            pid: ProviderSpec(id=pid, kind=p["kind"], paid=bool(p.get("paid", True)),
                              env=p.get("env"), keyring=p.get("keyring"))
            for pid, p in (data.get("providers") or {}).items()
        }
        self.prices: dict[str, dict[str, Price]] = {
            pid: {m: Price(float(v["input"]), float(v["output"])) for m, v in (models or {}).items()}
            for pid, models in (data.get("prices") or {}).items()
        }

    def spec(self, provider_id: str) -> ProviderSpec:
        if provider_id not in self.providers:
            raise ValueError(f"Unknown provider '{provider_id}'.")
        return self.providers[provider_id]

    def price(self, provider_id: str, model: str) -> Price | None:
        """None means 'unknown' -> policy denies paid usage."""
        if not self.spec(provider_id).paid:
            return Price(0.0, 0.0)
        return self.prices.get(provider_id, {}).get(model)

    def cost(self, provider_id: str, model: str, in_tok: int, out_tok: int) -> float:
        p = self.price(provider_id, model)
        if p is None:
            raise PermissionError(f"No price configured for {provider_id}/{model}.")
        return round((in_tok * p.input + out_tok * p.output) / 1_000_000, 6)


class CredentialBroker:
    """Keyring (Windows Credential Manager / macOS Keychain / Secret Service) then env vars."""

    def __init__(self, registry: Registry):
        self.registry = registry

    def _keyring_get(self, key: str) -> str | None:
        try:
            import keyring
            return keyring.get_password(KEYRING_SERVICE, key)
        except Exception as exc:  # no backend available, locked keychain, ...
            log.debug("keyring unavailable: %s", exc)
            return None

    def get(self, provider_id: str) -> str | None:
        spec = self.registry.spec(provider_id)
        if spec.kind == "ollama":
            return None
        secret = (spec.keyring and self._keyring_get(spec.keyring)) or (spec.env and os.getenv(spec.env))
        if not secret:
            raise PermissionError(f"No API key for '{provider_id}'. Run: agentcanvas set-key {provider_id}")
        redactor.register(secret)
        return secret

    def has(self, provider_id: str) -> bool:
        try:
            return self.registry.spec(provider_id).kind == "ollama" or bool(self.get(provider_id))
        except PermissionError:
            return False


@dataclass
class DiscoveredProvider:
    id: str
    kind: str
    available: bool
    hint: str
    models: list[str]
    priced_models: list[str]


class Discovery:
    TTL = 60.0

    def __init__(self, registry: Registry, broker: CredentialBroker, ollama_url: str):
        self.registry, self.broker, self.ollama_url = registry, broker, ollama_url
        self._cache: tuple[float, list[dict]] | None = None

    async def _models(self, spec: ProviderSpec, client: httpx.AsyncClient) -> tuple[bool, str, list[str]]:
        if spec.kind == "ollama":
            r = await client.get(f"{self.ollama_url}/api/tags")
            r.raise_for_status()
            names = sorted(m["name"] for m in r.json().get("models", []))
            return True, f"{len(names)} local models", names
        key = self.broker.get(spec.id)
        if spec.kind == "anthropic":
            r = await client.get("https://api.anthropic.com/v1/models?limit=100",
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
            r.raise_for_status()
            return True, "API key configured", [m["id"] for m in r.json().get("data", [])]
        if spec.kind == "gemini":
            r = await client.get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                                 headers={"x-goog-api-key": key})
            r.raise_for_status()
            names = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
                     if "generateContent" in m.get("supportedGenerationMethods", [])]
            return True, "API key configured", names
        return False, "unsupported kind", []

    async def discover(self) -> list[dict]:
        if self._cache and time.time() - self._cache[0] < self.TTL:
            return self._cache[1]
        out: list[DiscoveredProvider] = []
        async with httpx.AsyncClient(timeout=5.0) as client:
            for spec in self.registry.providers.values():
                try:
                    ok, hint, models = await self._models(spec, client)
                except PermissionError as exc:
                    ok, hint, models = False, str(exc), []
                except Exception as exc:
                    ok, hint, models = False, redactor.redact(f"unreachable: {type(exc).__name__}"), []
                priced = [m for m in models if self.registry.price(spec.id, m) is not None]
                out.append(DiscoveredProvider(spec.id, spec.kind, ok, hint, models, priced))
        result = [asdict(d) for d in out]
        self._cache = (time.time(), result)
        return result
