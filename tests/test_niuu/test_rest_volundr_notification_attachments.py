"""Guild facade for notification attachments (LEX-3057): node-routed URLs and the proxy."""

from __future__ import annotations

from typing import Any

import respx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from httpx import Response as HttpxResponse

from tests.test_niuu.test_rest_volundr import _client, _headers
from tests.test_niuu.test_rest_volundr_notifications import LOCAL, REMOTE, URL, _item, _page

LOCAL_NID = "33333333-3333-4333-8333-333333333333"
REMOTE_NID = "44444444-4444-4444-8444-444444444444"
MD = b"# digest"


def _attachment(nid: str, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "role": "primary" if index == 0 else "supporting",
        "kind": "markdown",
        "name": "digest.md",
        "mime": "text/markdown",
        "size": len(MD),
        "label": None,
        "alt": None,
        "content_url": f"/api/v1/forge/notifications/{nid}/attachments/{index}",
        "thumb_url": None,
        "poster": None,
        "state": "ready",
        "expires_at": None,
    }


def _with_attachments(item: dict, nid: str) -> dict:
    return {**item, "id": nid, "attachments": [_attachment(nid, 0), _attachment(nid, 1)]}


LOCAL_FEED = [_with_attachments(_item(1, 1), LOCAL_NID), {**_item(2, 3), "attachments": []}]
REMOTE_FEED = [_with_attachments(_item(10, 2), REMOTE_NID)]


def _embedded() -> FastAPI:
    app = FastAPI()

    @app.get("/api/v1/forge/notifications")
    async def feed(request: Request):
        return _page(LOCAL_FEED, request.query_params, default_limit=10)

    @app.get("/api/v1/forge/notifications/{notification_id}/attachments/{index}")
    async def attachment(notification_id: str, index: int):
        if notification_id != LOCAL_NID:
            return JSONResponse({"detail": "Notification not found"}, status_code=404)
        return Response(
            content=MD,
            media_type="text/markdown; charset=utf-8",
            headers={
                "cache-control": "private, max-age=86400, immutable",
                "x-content-type-options": "nosniff",
                "content-security-policy": "sandbox",
                "etag": '"abc"',
            },
        )

    return app


@respx.mock
def test_fleet_items_route_attachment_urls_to_the_owning_node():
    respx.get("http://remote/api/v1/forge/notifications").mock(
        side_effect=lambda request: HttpxResponse(
            200, json=_page(REMOTE_FEED, request.url.params, default_limit=10)
        )
    )
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    items = client.get(URL, params={"all_instances": "true"}, headers=_headers()).json()["items"]
    by_id = {item["id"]: item for item in items}
    assert [a["content_url"] for a in by_id[REMOTE_NID]["attachments"]] == [
        f"/api/v1/forge/notifications/{REMOTE_NID}/attachments/0?instance_id=remote",
        f"/api/v1/forge/notifications/{REMOTE_NID}/attachments/1?instance_id=remote",
    ]
    assert by_id[LOCAL_NID]["attachments"][0]["content_url"].endswith("/0?instance_id=local")
    assert by_id[LOCAL_NID]["attachments"][0]["kind"] == "markdown"


def test_attachment_proxy_keeps_the_safety_headers():
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    response = client.get(f"{URL}/{LOCAL_NID}/attachments/0", headers=_headers())
    assert response.status_code == 200 and response.content == MD
    assert response.headers["content-security-policy"] == "sandbox"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["etag"] == '"abc"'
    assert response.headers["cache-control"] == "private, max-age=86400, immutable"


@respx.mock
def test_attachment_proxy_follows_instance_id_and_preserves_refusals():
    remote = respx.get(f"http://remote{URL}/{REMOTE_NID}/attachments/1")
    client = _client([LOCAL, REMOTE], embedded_forge_app=_embedded())
    remote.respond(200, content=MD, headers={"content-type": "application/pdf"})
    ok = client.get(
        f"{URL}/{REMOTE_NID}/attachments/1", params={"instance_id": "remote"}, headers=_headers()
    )
    assert ok.status_code == 200 and ok.content == MD
    for status in (401, 404):
        remote.respond(status, json={"detail": "nope"})
        refused = client.get(
            f"{URL}/{REMOTE_NID}/attachments/1",
            params={"instance_id": "remote"},
            headers=_headers(),
        )
        assert refused.status_code == status
    assert client.get(f"{URL}/{LOCAL_NID}/attachments/-1", headers=_headers()).status_code == 422
