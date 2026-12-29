from pathlib import Path

import pytest
from starlette.exceptions import HTTPException

from naiad.spa import SPAStaticFiles


@pytest.fixture
def spa(tmp_path: Path) -> SPAStaticFiles:
    (tmp_path / "index.html").write_text('<script src="./assets/app.js"></script>', "utf-8")
    return SPAStaticFiles(directory=str(tmp_path), html=True)


async def _get(spa: SPAStaticFiles, url: str) -> str:
    scope = {"type": "http", "method": "GET", "path": url, "headers": []}
    response = await spa.get_response(spa.get_path(scope), scope)
    return bytes(response.body).decode()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("/planner", "./assets/app.js"),
        ("/settings/zones", "../assets/app.js"),  # reload/bookmark of a nested route
        ("/settings/", "../assets/app.js"),
        ("/a/b/c", "../../assets/app.js"),
    ],
)
async def test_shell_assets_resolve_from_any_route_depth(
    spa: SPAStaticFiles, url: str, expected: str
) -> None:
    assert f'src="{expected}"' in await _get(spa, url)


@pytest.mark.parametrize("url", ["/api", "/api/nope", "/assets/old-bundle.js"])
async def test_unknown_api_paths_and_assets_stay_404(spa: SPAStaticFiles, url: str) -> None:
    with pytest.raises(HTTPException) as exc:
        await _get(spa, url)
    assert exc.value.status_code == 404
