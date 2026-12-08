"""Notification attachments end to end over REST (LEX-3057, rich notifications S1).

Real pieces: the durable presented-file store on disk, the quota, the notification
service and both routers. Fakes: the notification repositories (in memory), the URL
fetcher and the session repository.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from identity.adapters.identity import EnvoyHeaderAuthenticationAdapter
from niuu.domain.notifications import (
    MAX_ATTACHMENT_BYTES,
    NotificationDraft,
    build_notification_turn,
)
from tests.conftest import InMemorySessionRepository, MockPodManager
from tests.support.notifications import InMemoryNotificationStore
from tests.test_adapters.test_rest_notifications import OwnerOnly, headers
from volundr.adapters.inbound.rest_notifications import (
    NotificationFeedResponse,
    NotificationResponse,
    create_notifications_router,
)
from volundr.adapters.outbound.local_presented_files import LocalPresentedFileStore
from volundr.domain.models import Session, SessionLogEntry
from volundr.domain.notification_ports import NotificationAttachmentUrlFetcher
from volundr.domain.notifications import (
    FetchedImage,
    Notification,
    NotificationAttachment,
    NotificationImage,
    NotificationImageError,
    NotificationImageTooLargeError,
)
from volundr.domain.presented_files import PresentedFileQuota
from volundr.domain.services.notification_attachments import NotificationAttachmentResolver
from volundr.domain.services.notifications import NotificationService
from volundr.domain.services.session import SessionService

PREFIX = "/api/v1/forge"
GOLDEN = Path(__file__).parents[1] / "fixtures" / "notify-attachments-golden.json"
MARKDOWN = b"# Afternoon digest\n\n- Pricing call moved to Thursday.\n"
PDF = b"%PDF-1.7\n1 0 obj << >> endobj\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
FAKE_PDF = b"<html><body><script>alert(1)</script></body></html>"
QUOTA = 4 * 1024 * 1024


class FakeUrlFetcher(NotificationAttachmentUrlFetcher):
    def __init__(self) -> None:
        self.bodies: dict[str, bytes] = {}
        self.calls: list[tuple[str, int]] = []

    async def fetch_document(self, url: str, *, max_bytes: int) -> FetchedImage:
        self.calls.append((url, max_bytes))
        if url not in self.bodies:
            raise NotificationImageError("example.com answered HTTP 404")
        data = self.bodies[url]
        if len(data) > max_bytes:
            raise NotificationImageTooLargeError(f"the file is larger than {max_bytes} bytes")
        return FetchedImage(content=data, content_type="application/octet-stream")


class Env:
    def __init__(self, root: Path, *, enabled: bool = True, quota: int = QUOTA) -> None:
        self.store = InMemoryNotificationStore()
        self.sessions = InMemorySessionRepository()
        self.files = LocalPresentedFileStore(str(root))
        self.quota = PresentedFileQuota(quota)
        self.fetcher = FakeUrlFetcher()
        self.resolver = NotificationAttachmentResolver(self.files, self.quota, self.fetcher)
        session_service = SessionService(self.sessions, MockPodManager(), authorization=OwnerOnly())
        self.service = NotificationService(
            self.store.feed,
            self.store.rule_repo,
            self.store.outbox,
            image_repository=self.store.images,
            image_scheduler=self.store.image_scheduler,
            reply_ready_enabled=False,
            reply_title_chars=80,
            reply_body_chars=100,
            sinks=[],
            attachments_enabled=enabled,
            attachments=self.resolver,
        )
        app = FastAPI()
        app.state.identity = EnvoyHeaderAuthenticationAdapter()
        app.include_router(
            create_notifications_router(
                self.service,
                session_service,
                prefix=PREFIX,
                default_page_size=10,
                max_page_size=20,
                image_cache_max_age_seconds=60,
            )
        )
        self.client = TestClient(app)

    async def session(self, owner: str = "owner-a") -> Session:
        session = Session(name=f"{owner}-s", owner_id=owner, tenant_id="tenant-a")
        await self.sessions.create(session)
        return session

    async def present(self, session: Session, name: str, data: bytes, n: int = 0) -> str:
        file_id = "pf_" + hashlib.sha256(f"{session.id}{name}{n}".encode()).hexdigest()[:32]
        await self.files.put(session.id, file_id, name=name, mime="text/plain", data=data)
        return file_id

    def submit(self, session: Session, user: str = "owner-a", **fields) -> object:
        body = {"kind": "milestone", "title": "Digest", "idempotency_key": "k1", **fields}
        return self.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications", json=body, headers=headers(user)
        )

    async def delete_session(self, session: Session) -> None:
        await self.files.delete_session(session.id)
        await self.sessions.delete(session.id)

    def feed(self, user: str = "owner-a") -> dict[str, dict]:
        response = self.client.get(f"{PREFIX}/notifications", headers=headers(user))
        assert response.status_code == 200
        return {item["id"]: item for item in response.json()["items"]}

    def get(self, nid: str, index: int, user: str | None = "owner-a", **kwargs):
        url = f"{PREFIX}/notifications/{nid}/attachments/{index}"
        return self.client.get(url, headers=headers(user) if user else {}, **kwargs)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path / "presented")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestSubmitWithAttachments:
    async def test_markdown_and_pdf_are_recorded_returned_and_listed(self, env):
        session = await env.session()
        md = await env.present(session, "digest-1400.md", MARKDOWN)
        pdf = await env.present(session, "pricing-notes.pdf", PDF)
        response = env.submit(
            session,
            details="## What happened",
            attachments=[
                {"file_id": md, "label": "Digest 14:00"},
                {"file_id": pdf, "label": "Pricing notes"},
            ],
            stream="digest",
            delivery="passive",
        )
        assert response.status_code == 201, response.text
        body = response.json()
        nid = body["id"]
        assert body["attachment_receipts"] == [
            {
                "index": 0,
                "file_id": md,
                "kind": "markdown",
                "mime": "text/markdown",
                "size": len(MARKDOWN),
                "sha256": _sha(MARKDOWN),
                "state": "ready",
            },
            {
                "index": 1,
                "file_id": pdf,
                "kind": "pdf",
                "mime": "application/pdf",
                "size": len(PDF),
                "sha256": _sha(PDF),
                "state": "ready",
            },
        ]
        item = env.feed()[nid]
        assert (item["details"], item["stream"], item["delivery"]) == (
            "## What happened",
            "digest",
            "passive",
        )
        assert (item["sensitivity"], item["supersedes"], item["superseded_by"]) == (
            "normal",
            None,
            None,
        )
        assert item["attachments"] == [
            {
                "index": 0,
                "role": "primary",
                "kind": "markdown",
                "name": "digest-1400.md",
                "mime": "text/markdown",
                "size": len(MARKDOWN),
                "label": "Digest 14:00",
                "alt": None,
                "content_url": f"/api/v1/forge/notifications/{nid}/attachments/0",
                "thumb_url": None,
                "poster": None,
                "state": "ready",
                "expires_at": None,
            },
            {
                "index": 1,
                "role": "supporting",
                "kind": "pdf",
                "name": "pricing-notes.pdf",
                "mime": "application/pdf",
                "size": len(PDF),
                "label": "Pricing notes",
                "alt": None,
                "content_url": f"/api/v1/forge/notifications/{nid}/attachments/1",
                "thumb_url": None,
                "poster": None,
                "state": "ready",
                "expires_at": None,
            },
        ]
        # The live item has the golden fixture's keys exactly.
        golden = json.loads(GOLDEN.read_text())["items"][0]
        assert set(item) == set(golden)
        assert set(item["attachments"][0]) == set(golden["attachments"][0])

    async def test_a_url_is_copied_once_into_the_session_store(self, env):
        session = await env.session()
        env.fetcher.bodies["https://example.com/files/chart.png"] = PNG
        response = env.submit(session, attachments=[{"url": "https://example.com/files/chart.png"}])
        assert response.status_code == 201, response.text
        [receipt] = response.json()["attachment_receipts"]
        assert (receipt["kind"], receipt["mime"], receipt["sha256"]) == (
            "image",
            "image/png",
            _sha(PNG),
        )
        assert env.fetcher.calls == [("https://example.com/files/chart.png", MAX_ATTACHMENT_BYTES)]
        stored = await env.files.get(session.id, receipt["file_id"])
        assert stored is not None and stored[0].name == "chart.png"
        assert env.get(response.json()["id"], 0).content == PNG

    async def test_a_retried_submit_copies_nothing_again(self, env):
        session = await env.session()
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF
        first = env.submit(session, attachments=[{"url": "https://example.com/a.pdf"}])
        again = env.submit(session, attachments=[{"url": "https://example.com/a.pdf"}])
        assert (first.status_code, again.status_code) == (201, 200)
        assert len(env.fetcher.calls) == 1
        assert again.json()["attachment_receipts"] == first.json()["attachment_receipts"]

    async def test_private_and_supersedes(self, env):
        session = await env.session()
        img = await env.present(session, "result.png", PNG)
        am = env.submit(session, correlation_id="digest-am", idempotency_key="am").json()
        pm = env.submit(
            session,
            correlation_id="digest-pm",
            supersedes="digest-am",
            sensitivity="private",
            attachments=[{"file_id": img, "alt": "A chart"}],
            idempotency_key="pm",
        ).json()
        feed = env.feed()
        assert feed[am["id"]]["superseded_by"] == pm["id"]
        assert feed[pm["id"]]["supersedes"] == "digest-am"
        assert feed[pm["id"]]["sensitivity"] == "private"
        assert feed[pm["id"]]["superseded_by"] is None
        assert feed[pm["id"]]["attachments"][0]["alt"] == "A chart"
        # Another owner's notification with the same correlation id is untouched.
        theirs = await env.session("owner-b")
        other = env.submit(theirs, "owner-b", correlation_id="digest-am", idempotency_key="b")
        env.submit(session, supersedes="digest-am", idempotency_key="pm2")
        assert env.feed("owner-b")[other.json()["id"]]["superseded_by"] is None

    async def test_the_stream_defaults_to_the_session(self, env):
        session = await env.session()
        nid = env.submit(session).json()["id"]
        assert env.feed()[nid]["stream"] == str(session.id)


class TestRefusals:
    async def test_an_unknown_file_is_404_and_names_the_attachment(self, env):
        session = await env.session()
        response = env.submit(session, attachments=[{"file_id": "pf_" + "0" * 32}])
        assert response.status_code == 404
        detail = response.json()["detail"]
        assert detail["code"] == "attachment_not_found"
        assert "attachments[0]" in detail["message"] and "present-file" in detail["message"]
        assert env.feed() == {}

    async def test_another_sessions_file_cannot_be_attached(self, env):
        mine, theirs = await env.session(), await env.session()
        file_id = await env.present(theirs, "a.md", MARKDOWN)
        assert env.submit(mine, attachments=[{"file_id": file_id}]).status_code == 404

    async def test_a_file_over_50_mib_is_413(self, env, tmp_path):
        big = Env(tmp_path / "big", quota=200 * 1024 * 1024)
        session = await big.session()
        file_id = await big.present(session, "huge.pdf", b"%PDF" + b"0" * MAX_ATTACHMENT_BYTES)
        response = big.submit(session, attachments=[{"file_id": file_id}])
        assert response.status_code == 413
        assert response.json()["detail"]["code"] == "attachment_too_large"
        assert "50 MiB" in response.json()["detail"]["message"]
        assert big.feed() == {}

    async def test_more_than_100_mib_in_all_is_413_and_nothing_is_copied(self, env, tmp_path):
        big = Env(tmp_path / "big", quota=400 * 1024 * 1024)
        session = await big.session()
        ids = [
            await big.present(session, f"p{i}.pdf", b"%PDF" + bytes([i]) * (40 * 1024 * 1024), i)
            for i in range(3)
        ]
        big.fetcher.bodies["https://example.com/a.pdf"] = PDF
        used = await big.files.total_bytes()
        response = big.submit(
            session,
            attachments=[{"file_id": i} for i in ids] + [{"url": "https://example.com/a.pdf"}],
        )
        assert response.status_code == 413
        assert response.json()["detail"]["code"] == "attachments_too_large"
        assert big.fetcher.calls == []  # refused before any url was fetched
        assert await big.files.total_bytes() == used
        assert big.feed() == {}

    async def test_a_url_over_50_mib_is_413(self, env):
        session = await env.session()
        env.fetcher.bodies["https://example.com/big.bin"] = b"x" * (MAX_ATTACHMENT_BYTES + 1)
        response = env.submit(session, attachments=[{"url": "https://example.com/big.bin"}])
        assert response.status_code == 413
        assert response.json()["detail"]["code"] == "attachment_too_large"

    async def test_an_unreachable_url_is_422_with_the_reason(self, env):
        session = await env.session()
        response = env.submit(session, attachments=[{"url": "https://example.com/gone.pdf"}])
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["code"] == "attachment_url_refused"
        assert "HTTP 404" in detail["message"]

    async def test_a_full_store_is_507_storage_full_and_nothing_is_half_written(self, tmp_path):
        env = Env(tmp_path / "small", quota=len(PDF) + 10)
        session = await env.session()
        file_id = await env.present(session, "a.md", b"# a")
        env.fetcher.bodies["https://example.com/a.pdf"] = PDF
        env.fetcher.bodies["https://example.com/b.pdf"] = PDF + b"b"
        used = await env.files.total_bytes()
        response = env.submit(
            session,
            attachments=[
                {"file_id": file_id},
                {"url": "https://example.com/a.pdf"},
                {"url": "https://example.com/b.pdf"},
            ],
        )
        assert response.status_code == 507
        detail = response.json()["detail"]
        assert detail["code"] == "storage_full"
        assert "presented_files.max_total_bytes" in detail["message"]
        assert await env.files.total_bytes() == used  # neither url copy was kept
        assert env.feed() == {}
        assert env.resolver.stats.storage_full == 1

    async def test_invalid_fields_are_422_naming_the_field(self, env):
        session = await env.session()
        response = env.submit(session, stream="Not Valid")
        assert response.status_code == 422
        assert any(e["loc"][-1] == "stream" for e in response.json()["detail"])
        response = env.submit(session, attachments=[{"path": "/etc/passwd"}])
        assert response.status_code == 422
        assert "attachments" in json.dumps(response.json()["detail"])

    async def test_attachments_without_a_store_are_refused_with_the_remedy(self, env):
        env.service._attachments = None
        session = await env.session()
        response = env.submit(session, attachments=[{"file_id": "pf_" + "1" * 32}])
        assert response.status_code == 503
        assert "presented_files.enabled" in response.json()["detail"]["message"]


class TestServing:
    async def test_headers_etag_and_range(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        pdf = await env.present(session, "notes.pdf", PDF)
        nid = env.submit(session, attachments=[{"file_id": md}, {"file_id": pdf}]).json()["id"]

        markdown = env.get(nid, 0)
        assert markdown.status_code == 200 and markdown.content == MARKDOWN
        assert markdown.headers["content-type"] == "text/markdown; charset=utf-8"
        assert markdown.headers["x-content-type-options"] == "nosniff"
        assert markdown.headers["content-security-policy"] == "sandbox"
        assert markdown.headers["cache-control"] == "private, max-age=86400, immutable"
        assert markdown.headers["etag"] == f'"{_sha(MARKDOWN)}"'

        document = env.get(nid, 1)
        assert document.headers["content-type"] == "application/pdf"
        assert "content-security-policy" not in document.headers
        assert document.headers["x-content-type-options"] == "nosniff"

        partial = env.client.get(
            f"{PREFIX}/notifications/{nid}/attachments/1",
            headers={**headers(), "range": "bytes=0-3"},
        )
        assert partial.status_code == 206 and partial.content == PDF[:4]

    async def test_a_pdf_named_html_file_is_served_as_sandboxed_html(self, env):
        session = await env.session()
        fake = await env.present(session, "report.pdf", FAKE_PDF)
        nid = env.submit(session, attachments=[{"file_id": fake}]).json()["id"]
        assert env.feed()[nid]["attachments"][0]["kind"] == "html"
        response = env.get(nid, 0)
        assert response.headers["content-type"] == "text/html; charset=utf-8"
        assert response.headers["content-security-policy"] == "sandbox"
        assert response.headers["x-content-type-options"] == "nosniff"

    async def test_deleting_the_session_keeps_the_file_and_the_item(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        await env.delete_session(session)
        assert await env.files.get(session.id, md) is None  # the session's own copy is gone
        response = env.get(nid, 0)
        assert response.status_code == 200 and response.content == MARKDOWN
        assert env.feed()[nid]["attachments"][0]["state"] == "ready"
        assert await env.files.total_bytes() == len(MARKDOWN)  # still counted once

    async def test_identical_bytes_are_kept_once(self, env):
        session = await env.session()
        a = await env.present(session, "a.md", MARKDOWN, 1)
        b = await env.present(session, "b.md", MARKDOWN, 2)
        env.submit(session, attachments=[{"file_id": a}, {"file_id": b}])
        assert await env.files.total_bytes() == 2 * len(MARKDOWN)  # two session copies
        await env.delete_session(session)
        assert await env.files.total_bytes() == len(MARKDOWN)  # one pinned copy

    async def test_owner_scoping_and_auth(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        assert env.get(nid, 0, user="owner-b").status_code == 404
        assert env.get(nid, 0, user=None).status_code == 401
        assert env.get(nid, 5).status_code == 404
        assert env.get("00000000-0000-0000-0000-000000000000", 0).status_code == 404

    async def test_thumbnails_are_404_until_s6(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        url = f"{PREFIX}/notifications/{nid}/attachments/0/thumb"
        response = env.client.get(url, headers=headers())
        assert response.status_code == 404 and "no thumbnail" in response.json()["detail"]
        assert env.client.get(url, headers=headers("owner-b")).status_code == 404

    async def test_bytes_lost_from_disk_are_404_and_logged(self, env, caplog):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = env.submit(session, attachments=[{"file_id": md}]).json()["id"]
        await env.delete_session(session)
        (env.files._root / "_pinned" / _sha(MARKDOWN)).unlink()
        response = env.get(nid, 0)
        assert response.status_code == 404 and "no longer on" in response.json()["detail"]
        assert "bytes are gone" in caplog.text


class TestStageRoute:
    async def test_stage_returns_file_ids_and_pins(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        env.fetcher.bodies["https://example.com/n.pdf"] = PDF
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": [{"file_id": md}, {"url": "https://example.com/n.pdf"}]},
            headers=headers(),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["enabled"] is True
        assert [a["kind"] for a in body["attachments"]] == ["markdown", "pdf"]
        assert [a["role"] for a in body["attachments"]] == ["primary", "supporting"]
        assert body["attachments"][1]["file_id"].startswith("pf_")
        assert await env.files.get_pinned(_sha(PDF)) is not None

    async def test_stage_refusals_and_access(self, env):
        session = await env.session()
        url = f"{PREFIX}/sessions/{session.id}/notifications/attachments"
        missing = {"attachments": [{"file_id": "pf_" + "2" * 32}]}
        response = env.client.post(url, json=missing, headers=headers())
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "attachment_not_found"
        assert env.client.post(url, json=missing, headers=headers("owner-b")).status_code == 403
        assert env.client.post(url, json={"attachments": []}, headers=headers()).status_code == 422

    async def test_stage_with_attachments_off(self, tmp_path):
        env = Env(tmp_path / "off", enabled=False)
        session = await env.session()
        response = env.client.post(
            f"{PREFIX}/sessions/{session.id}/notifications/attachments",
            json={"attachments": [{"file_id": "pf_" + "3" * 32}]},
            headers=headers(),
        )
        assert response.json() == {"enabled": False, "attachments": []}


class TestFlagOff:
    async def test_new_fields_are_accepted_and_ignored(self, tmp_path):
        env = Env(tmp_path / "off", enabled=False)
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        response = env.submit(
            session,
            details="d",
            attachments=[{"file_id": md}],
            sensitivity="private",
            delivery="silent",
            stream="digest",
            supersedes="x",
        )
        assert response.status_code == 201
        item = env.feed()[response.json()["id"]]
        assert item["attachments"] == [] and item["details"] is None
        assert (item["sensitivity"], item["delivery"], item["supersedes"]) == (
            "normal",
            "auto",
            None,
        )
        assert item["stream"] == str(session.id)
        assert await env.files.get_pinned(_sha(MARKDOWN)) is None


class TestProjectionAndLegacy:
    async def _project(self, env, session, draft: NotificationDraft, turn_id: str = "nt_1"):
        turn = build_notification_turn(
            draft, turn_id=turn_id, session_id=session.id, created_at="2026-12-08T10:00:00Z"
        )
        entry = SessionLogEntry(
            session_id=session.id,
            seq=1,
            kind="conversation.turn",
            payload={"type": "conversation.turn", "turn": turn},
            ts=datetime.now(UTC),
        )
        [created] = await env.service.project_log_entries(session, [entry])
        return str(created.id)

    async def test_a_turn_with_attachments_is_recorded_and_pinned(self, env):
        session = await env.session()
        md = await env.present(session, "digest.md", MARKDOWN)
        nid = await self._project(
            env,
            session,
            NotificationDraft(kind="milestone", title="t", attachments=[{"file_id": md}]),
        )
        await env.delete_session(session)
        assert env.get(nid, 0).content == MARKDOWN

    async def test_a_missing_file_in_a_turn_is_recorded_missing_and_logged(self, env, caplog):
        session = await env.session()
        draft = NotificationDraft(
            kind="milestone",
            title="t",
            attachments=[{"file_id": "pf_" + "4" * 32}, {"url": "https://example.com/x"}],
        )
        nid = await self._project(env, session, draft)
        attachments = env.feed()[nid]["attachments"]
        assert [a["state"] for a in attachments] == ["missing", "missing"]
        assert env.get(nid, 0).status_code == 404
        assert "is missing" in caplog.text
        assert env.resolver.stats.missing == 2

    async def test_legacy_image_and_file_links_map_to_attachments(self, env):
        session = await env.session()
        image = await env.present(session, "latency.png", PNG)
        numbers = await env.present(session, "numbers.csv", b"a,b\n1,2\n")
        links = [
            {"label": "Raw numbers", "kind": "file", "file_id": numbers},
            {"label": "PR", "kind": "pr", "url": "https://git/pr/1"},
        ]
        draft = NotificationDraft(
            kind="milestone",
            title="Chart",
            image={"file_id": image, "alt": "Latency by week"},
            links=links,
        )
        nid = await self._project(env, session, draft)
        item = env.feed()[nid]
        assert [(a["role"], a["kind"], a["label"], a["alt"]) for a in item["attachments"]] == [
            ("primary", "image", None, "Latency by week"),
            ("supporting", "text", "Raw numbers", None),
        ]
        # Old readers keep image and links exactly as before.
        assert item["links"] == [
            {"label": "Raw numbers", "url": None, "kind": "file", "file_id": numbers},
            {"label": "PR", "url": "https://git/pr/1", "kind": "pr", "file_id": None},
        ]
        assert item["image_state"] == "pending"

    async def test_old_shape_items_are_unchanged_with_attachments_on_or_off(self, tmp_path):
        """image/links and every pre-existing key are byte for byte the same."""
        drafts = NotificationDraft(
            kind="milestone",
            title="Chart",
            body="b",
            image={"url": "https://example.com/c.png", "alt": "C"},
            links=[{"label": "PR", "kind": "pr", "url": "https://git/pr/1"}],
        )
        items = []
        for name, enabled in (("on", True), ("off", False)):
            env = Env(tmp_path / name, enabled=enabled)
            session = await env.session()
            session_id = UUID("7b2e4c1a-0d3f-4e5a-9b6c-1f2a3b4c5d6e")
            session = session.model_copy(update={"id": session_id})
            await self._project(env, session, drafts)
            [item] = env.feed().values()
            items.append({k: v for k, v in item.items() if k != "created_at"})
        assert items[0] == items[1]
        assert items[0]["attachments"] == []

    async def test_explicit_attachments_turn_off_the_legacy_mapping(self, env):
        session = await env.session()
        image = await env.present(session, "a.png", PNG)
        md = await env.present(session, "d.md", MARKDOWN)
        draft = NotificationDraft(
            kind="milestone", title="t", image={"file_id": image}, attachments=[{"file_id": md}]
        )
        nid = await self._project(env, session, draft)
        assert [a["kind"] for a in env.feed()[nid]["attachments"]] == ["markdown"]


class TestGoldenFixture:
    """The fixture shared with the app (LEX-3060) round-trips through the serializer."""

    def test_round_trip(self) -> None:
        golden = json.loads(GOLDEN.read_text())
        read_ids = set()
        items = []
        for raw in golden["items"]:
            notification = _notification_from(raw)
            if raw["read"] and raw["seq"] > golden["read_through_seq"]:
                read_ids.add(notification.id)
            items.append(
                NotificationResponse.build(notification, golden["read_through_seq"], read_ids)
            )
        page = NotificationFeedResponse(
            revision=golden["revision"],
            items=items,
            next_before=golden["next_before"],
            head_seq=golden["head_seq"],
            read_through_seq=golden["read_through_seq"],
            unread_count=golden["unread_count"],
        )
        assert page.model_dump(mode="json") == golden

    def test_fixture_covers_the_four_cases(self) -> None:
        items = json.loads(GOLDEN.read_text())["items"]
        digest, private, legacy, superseded = items
        assert [a["kind"] for a in digest["attachments"]] == ["markdown", "pdf"]
        assert (digest["stream"], digest["delivery"]) == ("digest", "passive")
        assert private["sensitivity"] == "private"
        assert [a["kind"] for a in private["attachments"]] == ["image"]
        assert superseded["superseded_by"] == digest["id"]
        assert legacy["image"] is not None and legacy["links"][0]["kind"] == "file"


def _notification_from(raw: dict) -> Notification:
    metadata = {"turn_id": raw["turn_id"]}
    for key in ("details", "supersedes"):
        if raw[key] is not None:
            metadata[key] = raw[key]
    for key, default in (("sensitivity", "normal"), ("delivery", "auto")):
        if raw[key] != default:
            metadata[key] = raw[key]
    if raw["stream"] != raw["session_id"]:
        metadata["stream"] = raw["stream"]
    image = raw["image"]
    return Notification(
        id=raw["id"],
        seq=raw["seq"],
        dedupe_key=f"golden:{raw['id']}",
        session_id=raw["session_id"],
        session_seq=raw["session_seq"],
        session_name=raw["session_name"],
        owner_id=raw["owner_id"],
        kind=raw["kind"],
        severity=raw["severity"],
        source=raw["source"],
        title=raw["title"],
        body=raw["body"],
        links=raw["links"],
        engine=raw["engine"],
        correlation_id=raw["correlation_id"],
        metadata=metadata,
        created_at=raw["created_at"],
        image=NotificationImage(
            state=raw["image_state"],
            alt=image["alt"],
            mime=image["mime"],
            width=image["width"],
            height=image["height"],
        )
        if image
        else None,
        superseded_by=raw["superseded_by"],
        attachments=[
            NotificationAttachment(
                index=a["index"],
                role=a["role"],
                file_id="pf_" + "c" * 32,
                kind=a["kind"],
                name=a["name"],
                mime=a["mime"],
                size=a["size"],
                sha256="0" * 64,
                label=a["label"],
                alt=a["alt"],
                state=a["state"],
            )
            for a in raw["attachments"]
        ],
    )
