"""Serves the built screen (ui/dist). No server-side rendering: these are three static files."""

from __future__ import annotations

from typing import Any

from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

HEADERS = {
    # The screen shows text that strangers sent. React escapes it; if that ever fails, the browser still refuses to
    # run any script that is not one of our files, or to send data anywhere else.
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class Screen(StaticFiles):
    def __init__(self, directory: str) -> None:
        super().__init__(directory=directory, html=True)

    def file_response(self, full_path: Any, stat_result: Any, scope: Scope, status_code: int = 200) -> Response:
        r = super().file_response(full_path, stat_result, scope, status_code)
        r.headers.update(HEADERS)
        # Files in /assets have a hash of their content in the name, so they never change; index.html does.
        hashed = str(scope["path"]).startswith("/assets/")
        r.headers["Cache-Control"] = "public, max-age=31536000, immutable" if hashed else "no-cache"
        return r
