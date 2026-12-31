"""What an admin of a project does alone: the project itself, its API keys, and who is in it."""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
from typing import Any


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`."""
