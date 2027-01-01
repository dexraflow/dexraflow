"""Connecting HubSpot with its own login, in the browser of the admin who began it."""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
from typing import Any


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`."""
