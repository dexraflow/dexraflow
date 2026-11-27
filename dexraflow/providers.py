"""AI model providers for `ask`, behind one small interface.

A provider gets a system prompt, a JSON payload and an output schema, and returns the
model's answer as a dict. It never sees anything else, and its answer is treated as
untrusted data: `dexraflow/ask.py` validates it before anything is shown or changed.
"""
from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from typing import Any, Callable

DEFAULT_MODEL = "claude-opus-5-5"
KEY_ENV, MODEL_ENV, PROVIDER_ENV = "ANTHROPIC_API_KEY", "DEXRAFLOW_AI_MODEL", "DEXRAFLOW_AI_PROVIDER"
NO_KEY_HELP = (f"`ask` needs an AI key and none is set.\n"
               f"  1. Create a key at https://platform.claude.com (API keys).\n"
               f"  2. Add this line to your .env file:  {KEY_ENV}=<your key>\n"
               f"  3. Optional: {MODEL_ENV}=<model name> (default {DEFAULT_MODEL}).\n"
               f"Everything else works without a key, including `suggest`.")


class ProviderError(RuntimeError):
    pass


class MissingKey(ProviderError):
    pass


class Provider(ABC):
    name = "provider"

    @abstractmethod
    def propose(self, system: str, payload: dict, schema: dict) -> Any:
        """Return the model's answer to `payload` as parsed JSON matching `schema`."""


class AnthropicProvider(Provider):
    name = "anthropic"

    def __init__(self, api_key: str | None = None, model: str | None = None):
        key = api_key or os.environ.get(KEY_ENV, "")
        if not key:
            raise MissingKey(NO_KEY_HELP)
        try:
            import anthropic
        except ImportError as e:
            raise ProviderError("The Anthropic SDK is not installed. Run: pip install anthropic") from e
        self._anthropic = anthropic
        self._client = anthropic.Anthropic(api_key=key)
        self.model = model or os.environ.get(MODEL_ENV) or DEFAULT_MODEL

    def propose(self, system: str, payload: dict, schema: dict) -> Any:
        a = self._anthropic
        try:
            # Structured output: the reply is JSON that matches `schema`. Thinking is adaptive by default.
            response = self._client.messages.create(
                model=self.model, max_tokens=4000, system=system,
                messages=[{"role": "user", "content": json.dumps(payload)}],
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
            )
        except a.AuthenticationError as e:
            raise ProviderError(f"The AI key was rejected. Check {KEY_ENV} in .env.") from e
        except a.NotFoundError as e:
            raise ProviderError(f"The model '{self.model}' was not found. Check {MODEL_ENV}.") from e
        except a.RateLimitError as e:
            raise ProviderError("The AI provider is rate limiting this key. Try again in a minute.") from e
        except a.APIStatusError as e:
            raise ProviderError(f"The AI provider returned an error (HTTP {e.status_code}).") from e
        except a.APIConnectionError as e:
            raise ProviderError("Could not reach the AI provider. Check the network connection.") from e
        if response.stop_reason == "refusal":
            return {"status": "refuse", "message": "The model declined this request.", "changes": []}
        if response.stop_reason == "max_tokens":
            raise ProviderError("The model's answer was cut off. Try a shorter request.")
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            return json.loads(text)
        except ValueError as e:
            raise ProviderError("The model did not return valid JSON.") from e


class FakeProvider(Provider):
    """For tests and the built-in demo: returns canned answers and records what it was sent."""
    name = "fake"

    def __init__(self, reply: Any | Callable[[dict], Any]):
        self.reply, self.calls = reply, []

    def propose(self, system: str, payload: dict, schema: dict) -> Any:
        self.calls.append({"system": system, "payload": payload, "schema": schema})
        return self.reply(payload) if callable(self.reply) else self.reply


def get_provider() -> Provider:
    name = (os.environ.get(PROVIDER_ENV) or "anthropic").lower()
    if name == "anthropic":
        return AnthropicProvider()
    raise ProviderError(f"Unknown AI provider '{name}'. Supported: anthropic.")
