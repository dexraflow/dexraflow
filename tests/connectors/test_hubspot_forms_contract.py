"""HubSpot forms, the reference lead source, against the lead source contract."""
from pathlib import Path
from types import SimpleNamespace

from dexraflow.crm.hubspot import HubSpotCRM
from dexraflow.sources.hubspot_forms import HubSpotForms
from dexraflow.testing import LeadSourceContract


class TestHubSpotForms(LeadSourceContract):
    fixtures = Path(__file__).parent / "fixtures" / "hubspot_forms"

    def make_source(self, http):
        crm = HubSpotCRM(self.CREDENTIAL, "424242", allowed_writes=set(), session=http)
        return HubSpotForms(), SimpleNamespace(crm=crm, storage=None, rules={"hubspot_form_ids": ["form-1"]})
