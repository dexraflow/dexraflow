"""Steps that the policy does not cover: what failed there is said, and nobody is told about a record that was never written."""
import pytest
from batch_world import Flow

from dexraflow.recovery.n8n import normalize

HUBSPOT = {"authentication": "appToken"}


# ---------------------------------------------------------------- what n8n leaves out of a HubSpot node
@pytest.mark.parametrize("parameters, goes_on", [({}, True), ({"resource": "deal"}, True), ({"resource": "company"}, True), ({"resource": "contactList"}, True), ({"resource": "form"}, False),
                                                 ({"resource": "deal", "operation": "search"}, False), ({"resource": "form", "operation": "submit"}, False)])
def test_a_hubspot_operation_that_n8n_left_out_is_the_default_of_its_record(parameters, goes_on):
    f = Flow(("Webhook", "webhook"), ("Enrich", "httpRequest"), ("Save", "hubspot"), ("Tell", "slack"), Save={"typeVersion": 2.1, "parameters": {**HUBSPOT, **parameters}})
    f.link("Webhook", "Enrich", "Save", "Tell").ran("Webhook", [{"email": "ada@example.com"}]).fails("Enrich", "Webhook", 0)
    e = normalize(f.raw(), "n8n.example.com")
    assert ("Tell" in e.due, "Tell" in e.blocked) == (goes_on, not goes_on)
