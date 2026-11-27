"""HubSpot, the reference CRM connector, against the CRM contract."""
from pathlib import Path

from dexraflow.crm.hubspot import HubSpotCRM
from dexraflow.testing import CRMContract


class TestHubSpot(CRMContract):
    fixtures = Path(__file__).parent / "fixtures" / "hubspot"

    def make_connector(self, http, writes_on):
        return HubSpotCRM(self.CREDENTIAL, "424242", allowed_writes={"424242"} if writes_on else set(), session=http)
