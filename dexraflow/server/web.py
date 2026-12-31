"""The console's login and sessions, and what is answered before anybody is known."""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
from typing import Any


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`."""
