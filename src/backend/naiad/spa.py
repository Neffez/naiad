"""Static hosting of the built frontend with client-side-routing fallback."""

from pathlib import Path

from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import Scope


class SPAStaticFiles(StaticFiles):
    """Serves the SPA shell for unknown client-side routes.

    An unknown API path or a missing build asset stays a real 404 — otherwise API
    clients (and typos in fetch calls), or a browser asking for a bundle of a previous
    version, would get index.html with a 200.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            route = scope["path"].removeprefix(scope.get("root_path", "")).lstrip("/")
            is_file_route = route == "api" or route.startswith(("api/", "assets/"))
            if exc.status_code != 404 or is_file_route:
                raise
            return self._shell(depth=route.count("/"))

    def _shell(self, depth: int) -> Response:
        """index.html with its relative URLs adjusted to the depth of the route.

        The build references its assets relatively ("./assets/…") so that it works
        behind any ingress prefix. On a nested route ("/settings/zones") the browser
        resolves those against "/settings/", so a reload or bookmark would load
        nothing: step up one level per path segment instead.
        """
        html = (Path(str(self.directory)) / "index.html").read_text(encoding="utf-8")
        if depth:
            html = html.replace('="./', '="' + "../" * depth)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
