# ruff: noqa: F811  (pytest fixtures imported from the broker tests)
"""The broker's notify with attachments (LEX-3057): durable first, Forge checks, then the turn."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from niuu.domain.notifications import draft_from_log_payload
from tests.test_skuld.test_forge_mcp_broker import (  # noqa: F401  (fixtures)
    NOTIFY,
    SESSION_ID,
    FakeForge,
    _call,
    flushing,
    forge,
)

MD_ID = "pf_" + "1" * 32
PDF_ID = "pf_" + "2" * 32
URL_COPY_ID = "pf_" + "3" * 32
PRESENTED = f"/api/v1/forge/sessions/{SESSION_ID}/files/presented"
STAGE = f"/api/v1/forge/sessions/{SESSION_ID}/notifications/attachments"


@pytest.fixture(autouse=True)
def _staging_dir(flushing, tmp_path):  # noqa: F811
    """Stage presented files under the test's tmp dir (as a local Forge configures it)."""
    flushing._settings.presented_files_dir = str(tmp_path / "staging")


def _stage(broker, file_id: str, data: bytes, *, name: str, durable: bool = False) -> Path:
    root = Path(broker._settings.presented_files_path).expanduser()
    folder = root / file_id
    folder.mkdir(parents=True)
    (folder / "content").write_bytes(data)
    (folder / "presented.json").write_text(json.dumps({"name": name, "mime": "text/plain"}))
    if durable:
        (folder / "durable.json").write_text(json.dumps({"file_id": file_id}))
    return folder


def _staged_answer(request: httpx.Request) -> httpx.Response:
    refs = json.loads(request.content)["attachments"]
    out = []
    for index, ref in enumerate(refs):
        out.append(
            {
                "index": index,
                "file_id": ref.get("file_id") or URL_COPY_ID,
                "role": ref["role"],
                "kind": "pdf" if ref.get("url") else "markdown",
                "name": "n",
                "mime": "application/pdf" if ref.get("url") else "text/markdown",
                "size": 10,
                "sha256": "a" * 64,
                "label": ref.get("label"),
                "alt": ref.get("alt"),
                "state": "ready",
            }
        )
    return httpx.Response(200, json={"enabled": True, "attachments": out})


def _turns(forge: FakeForge) -> list[dict]:
    return [e for e in forge.logged if e["payload"].get("type") == "conversation.turn"]


class TestNotifyWithAttachments:
    async def test_uploads_pending_files_then_stages_then_writes_file_ids(
        self, flushing, forge
    ) -> None:
        _stage(flushing, MD_ID, b"# digest", name="digest.md")
        _stage(flushing, PDF_ID, b"%PDF", name="notes.pdf", durable=True)
        forge.routes[("PUT", f"{PRESENTED}/{MD_ID}")] = lambda r: httpx.Response(
            200, json={"file_id": MD_ID, "url": None}
        )
        forge.routes[("POST", STAGE)] = _staged_answer
        attachments = [
            {"file_id": MD_ID, "label": "Digest 14:00"},
            {"file_id": PDF_ID},
            {"url": "https://example.com/chart.pdf"},
        ]
        result = await _call(
            flushing,
            "notify",
            {**NOTIFY, "attachments": attachments, "stream": "digest", "delivery": "passive"},
        )

        assert result["isError"] is False, result
        payload = result["structuredContent"]
        assert [a["file_id"] for a in payload["attachments"]] == [MD_ID, PDF_ID, URL_COPY_ID]
        assert set(payload["attachments"][0]) == {
            "index",
            "file_id",
            "kind",
            "mime",
            "size",
            "sha256",
            "state",
        }
        paths = [(r.method, r.url.path) for r in forge.requests]
        put, stage = ("PUT", f"{PRESENTED}/{MD_ID}"), ("POST", STAGE)
        assert put in paths and stage in paths and paths.index(put) < paths.index(stage)
        assert ("PUT", f"{PRESENTED}/{PDF_ID}") not in paths  # already durable
        # The turn names only file ids Forge keeps, with the rich fields.
        [entry] = _turns(forge)
        draft = draft_from_log_payload(entry["payload"])[1]
        assert [ref.file_id for ref in draft.attachments] == [MD_ID, PDF_ID, URL_COPY_ID]
        assert [ref.url for ref in draft.attachments] == [None, None, None]
        assert draft.attachments[0].label == "Digest 14:00"
        assert (draft.stream, draft.delivery.value) == ("digest", "passive")

    async def test_a_refusal_fails_the_call_and_writes_no_turn(self, flushing, forge) -> None:
        _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
        forge.routes[("POST", STAGE)] = lambda r: httpx.Response(
            507,
            json={
                "detail": {
                    "code": "storage_full",
                    "message": "raise presented_files.max_total_bytes",
                }
            },
        )
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert "507" in text and "storage_full: raise presented_files.max_total_bytes" in text
        assert _turns(forge) == []

    async def test_an_unknown_file_is_refused_before_forge_is_asked(self, flushing, forge) -> None:
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True
        assert "no presented file" in result["content"][0]["text"]
        assert not any(r.url.path == STAGE for r in forge.requests)
        assert _turns(forge) == []

    @pytest.mark.parametrize(
        ("marker", "answer", "message"),
        [
            ("refused.json", None, "refused to keep"),
            (None, httpx.Response(503, json={"detail": "busy"}), "send the notification again"),
            (
                None,
                httpx.Response(
                    507,
                    json={"detail": {"code": "presented_files_quota", "message": "quota full"}},
                ),
                "storage_full",
            ),
            ("no-record", None, "present the file again"),
        ],
    )
    async def test_a_file_forge_does_not_hold_yet(
        self, flushing, forge, marker, answer, message
    ) -> None:
        folder = _stage(flushing, MD_ID, b"# digest", name="digest.md")
        if marker == "refused.json":
            (folder / "refused.json").write_text("{}")
        if marker == "no-record":
            (folder / "presented.json").unlink()
        if answer is not None:
            forge.routes[("PUT", f"{PRESENTED}/{MD_ID}")] = lambda r: answer
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True
        assert message in result["content"][0]["text"]
        assert _turns(forge) == []

    async def test_attachments_off_on_forge_sends_without_them_and_says_so(
        self, flushing, forge
    ) -> None:
        _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
        forge.routes[("POST", STAGE)] = lambda r: httpx.Response(
            200, json={"enabled": False, "attachments": []}
        )
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        payload = result["structuredContent"]
        assert payload["attachments"] == []
        assert "turned off" in payload["attachments_warning"]
        [entry] = _turns(forge)
        assert draft_from_log_payload(entry["payload"])[1].attachments is None

    async def test_an_unexpected_answer_shape_fails(self, flushing, forge) -> None:
        _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
        forge.routes[("POST", STAGE)] = lambda r: httpx.Response(
            200, json={"enabled": True, "attachments": []}
        )
        result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
        assert result["isError"] is True and "unexpected shape" in result["content"][0]["text"]

    async def test_without_attachments_nothing_extra_is_called(self, flushing, forge) -> None:
        result = await _call(flushing, "notify", NOTIFY)
        assert result["structuredContent"]["attachments"] == []
        assert not any(r.url.path == STAGE for r in forge.requests)
