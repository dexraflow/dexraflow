"""What a person looks at before they decide, and nothing that changes anything."""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
from typing import Any


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`."""
