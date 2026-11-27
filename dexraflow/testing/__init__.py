"""Tools for testing connectors without touching a real service.

  FakeHTTP        plays back recorded-style fixtures in place of the network
  CRMContract, LeadSourceContract, NotifierContract
                  one reusable test suite per connector type; any connector must pass its suite
"""
from .contracts import CRMContract, LeadSourceContract, NotifierContract
from .fake_http import FakeHTTP, FixtureError, load_fixture

__all__ = ["FakeHTTP", "FixtureError", "load_fixture", "CRMContract", "LeadSourceContract", "NotifierContract"]
