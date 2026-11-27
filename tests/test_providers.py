"""The provider interface and the guard on the model input. No live API calls."""
import pytest

from dexraflow import ask as asklib
from dexraflow import providers


def test_the_guard_stops_a_payload_that_contains_an_email():
    with pytest.raises(asklib.AskError):
        asklib.assert_no_lead_data({"rules": {"note": "ask ada@example.com"}})


def test_anthropic_provider_request_shape(monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    sent = {}

    class Block:
        type, text = "text", '{"status": "clarify", "message": "Which wait?", "changes": []}'

    class Response:
        stop_reason, content = "end_turn", [Block()]

    class Client:
        def __init__(self, api_key):
            self.messages = self

        def create(self, **kw):
            sent.update(kw)
            return Response()
    monkeypatch.setattr(anthropic, "Anthropic", Client)
    monkeypatch.setenv(providers.KEY_ENV, "test-key-not-real")
    monkeypatch.delenv(providers.MODEL_ENV, raising=False)
    p = providers.AnthropicProvider()
    assert p.propose("SYS", {"request": "x"}, asklib.output_schema())["status"] == "clarify"
    assert sent["model"] == providers.DEFAULT_MODEL and sent["messages"] == [{"role": "user", "content": '{"request": "x"}'}]
    assert sent["output_config"]["format"]["type"] == "json_schema" and "tools" not in sent


def test_missing_key_explains_how_to_set_one(monkeypatch):
    monkeypatch.delenv(providers.KEY_ENV, raising=False)
    monkeypatch.delenv(providers.PROVIDER_ENV, raising=False)
    with pytest.raises(providers.MissingKey, match="ANTHROPIC_API_KEY="):
        providers.get_provider()
    monkeypatch.setenv(providers.PROVIDER_ENV, "made-up")
    with pytest.raises(providers.ProviderError, match="Unknown AI provider"):
        providers.get_provider()


def test_fake_provider_records_what_it_was_sent():
    p = providers.FakeProvider(lambda payload: {"echo": payload["request"]})
    assert p.propose("SYS", {"request": "x"}, {"type": "object"}) == {"echo": "x"} and p.calls[0]["system"] == "SYS"
