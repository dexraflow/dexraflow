"""A key that a connector was given never shows up in a text, wherever it came from."""
import base64

import pytest

from dexraflow import errors
from dexraflow.crm.hubspot import HubSpotCRM
from dexraflow.recovery.lemlist import LemlistCampaigns
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.recovery.slack import SlackChannels


@pytest.fixture(autouse=True)
def nothing_left_over(monkeypatch):
    monkeypatch.setattr(errors, "_GIVEN", set())


@pytest.mark.parametrize("connect", [lambda k: N8nEvidence("https://n8n.example.com/api/v1", k), LemlistCampaigns, SlackChannels, lambda k: HubSpotCRM(k, "4242")])
def test_a_key_that_is_not_in_the_environment_is_hidden_too(connect):
    key = "Q7" * 16                         # no pattern would find it
    assert key in errors.mask(f"it said {key}")
    connect(f" {key} " if connect in (LemlistCampaigns, SlackChannels) else key)
    assert errors.mask(f"it said {key}") == "it said ***"
    assert key not in errors.render(errors.DexraflowError("DX602", f"wrong: {key}"), debug=True)


def test_an_empty_or_short_key_hides_no_ordinary_text():
    for key in ("", "  ", "lead", "made-up-key"):
        SlackChannels(key)
    assert errors.mask("a made-up-key for a lead") == "a made-up-key for a lead"


def test_a_key_over_two_lines_and_the_form_lemlist_gets_are_hidden():
    LemlistCampaigns("Z9" * 12)
    SlackChannels("first-half-of-a-key\nsecond-half-of-a-key")
    said = f"{base64.b64encode((':' + 'Z9' * 12).encode()).decode()} | first-half-of-a-key | second-half-of-a-key"
    assert errors.mask(said) == "*** | *** | ***"


def test_a_connector_can_be_made_without_a_key_as_before():
    assert HubSpotCRM(None, "4242") and N8nEvidence("https://n8n.example.com/api/v1", None) and errors.hide(None) is None
