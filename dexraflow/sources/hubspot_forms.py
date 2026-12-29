"""Demo requests from HubSpot forms (the form ids listed in rules.yaml).

The scorecard and look-back audit show each form by its name in HubSpot. When a name
cannot be read, the form's id is shown instead and `notes` says why.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ..capabilities import ConnectorError
from ..promises import TYPES
from .base import LeadSource


class HubSpotForms(LeadSource):
    name = "hubspot_forms"
    kind = "form"
    status = "official"
    env_vars = ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID")
    promises = (TYPES["form_to_contact"],)      # a form fill becomes a contact (rules.yaml: form_to_contact_minutes)
    coverage_notes = ("Submissions HubSpot blocked as spam. They are not available through the API, and HubSpot "
                      "deletes them after 90 days.",)

    def __init__(self) -> None:
        self._labels: dict[str, str] | None = None      # form id -> how it is shown, filled on first use
        self.notes: list[str] = []                       # one sentence per form whose name could not be read

    def fetch(self, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        out: list[dict] = []
        for form_id in self.parts(ctx):
            out += self.fetch_part(form_id, since, until, ctx)
        return out

    def parts(self, ctx: Any) -> list[str]:
        if not hasattr(ctx.crm, "form_submissions"):
            return []
        return [str(f) for f in ctx.rules.get("hubspot_form_ids") or []]

    def _read_names(self, ctx: Any) -> dict[str, str]:
        """{form id: label} for every listed form: one read each, done once."""
        ids = self.parts(ctx)
        names: dict[str, str | None] = {}
        self.notes = []
        for form_id in ids:
            names[form_id], why = None, "HubSpot does not know this form id"
            try:
                names[form_id] = ctx.crm.form_name(form_id)
            except AttributeError:
                why = "the connected CRM cannot read form names"
            except ConnectorError as e:
                why = "the key lacks the scope `forms`" if getattr(e, "status", None) == 403 else "HubSpot did not give it"
            if not names[form_id]:
                self.notes.append(f"The name of HubSpot form {form_id} could not be read ({why}), so its id is shown.")
        shared = {n for n in names.values() if n and list(names.values()).count(n) > 1}
        return {i: (f"{n} ({i})" if n in shared else n) if n else f"HubSpot form {i}" for i, n in names.items()}

    def part_label(self, part: str, ctx: Any = None) -> str:
        """The form's name in HubSpot. Without `ctx`, or when the name cannot be read: its id."""
        if self._labels is None and ctx is not None:
            self._labels = self._read_names(ctx)
        return (self._labels or {}).get(part) or f"HubSpot form {part}"

    def fetch_part(self, part: str, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        submissions = ctx.crm.form_submissions(part, since, until)
        if not submissions:
            return []
        label = self.part_label(part, ctx)
        return [{**s, "source": label, "form": label} for s in submissions]
