"""The console: three files and the logo, sent as they are. It is a program like any other: whatever it shows or does, it asks the API for."""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
from pathlib import Path
from typing import Any

from fastapi.responses import RedirectResponse, Response

HERE = Path(__file__).resolve().parent
FILES = {"": ("console/index.html", "text/html"), "app.js": ("console/app.js", "text/javascript"), "style.css": ("console/style.css", "text/css"),
         "mark.svg": ("../assets/dexraflow-mark.svg", "image/svg+xml"), "mark-reversed.svg": ("../assets/dexraflow-mark-reversed.svg", "image/svg+xml")}
# Nothing from anywhere else, nothing written into the page itself, and no frame around it. So a value that somehow became HTML would still do nothing.
HEADERS = {"Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
           "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY", "Cross-Origin-Opener-Policy": "same-origin"}


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`. They are no part of the API's description, and need no login: they hold nothing of anybody."""
    @p.app.get("/console", include_in_schema=False)
    def without_the_slash() -> Response:
        return RedirectResponse("/console/", 308, HEADERS)

    def serve(name: str, path: str, kind: str) -> None:
        body = (HERE / path).read_bytes()       # when the server starts, so that a file that is missing in the package is seen then

        @p.app.get(f"/console/{name}", include_in_schema=False)
        def page() -> Response:
            return Response(body, media_type=kind, headers=HEADERS)
    for name, (path, kind) in FILES.items():
        serve(name, path, kind)
