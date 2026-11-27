"""The lead source contract: where demo requests come from (form tools and webhooks).

A source is one file in this folder with a `LeadSource` subclass. It only reads.

A submission is a dict:
  email         str, lower case (a row with no email must be skipped, not raised on)
  submitted_at  timezone-aware datetime
  source        str, a label such as the form's name
  values        dict of the form fields, including "email"
Optional keys `origin` and `fields` are kept on the stored lead.

The contract tests in `dexraflow/testing/contracts.py` check all of this for any source.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from ..capabilities import READ_SUBMISSIONS, Connector, ConnectorError


class SourceError(ConnectorError):
    """The source could not be reached, refused the credentials, or answered with an error."""


class LeadSource(Connector, ABC):
    name = "source"
    capabilities = frozenset({READ_SUBMISSIONS})

    @abstractmethod
    def fetch(self, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        """Submissions in a time window.

        Input: `since` and `until`, timezone-aware datetimes (inclusive); `ctx`, which gives
               access to `ctx.crm`, `ctx.storage` and `ctx.rules`.
        Output: a list of submission dicts, every page of results, only those inside the
                window; an empty list when there are none. Rows with no email are skipped.
        Errors: ConnectorError on wrong or expired credentials or a failed request. Must
                retry on a rate limit (HTTP 429) instead of failing at once.
        Writes: no. A source never changes anything.
        """
