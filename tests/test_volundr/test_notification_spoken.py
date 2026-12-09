"""LEX-3067: a voice client reports it spoke a notification (PUT …/spoken)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.support.forge_session import PREFIX, bearer, build_forge_app
from volundr.domain.models import Principal
from volundr.domain.notifications import NotificationValidationError

#: The allow-all identity's anonymous principal: the owner in these tests.
DEV = "dev-user"
SPEAK = {"text": "Synthetic: the build is green.", "priority": "now"}


def _submit(forge, session_id, key: str, **fields: Any) -> dict:
    body = {"kind": "milestone", "title": key, "idempotency_key": key, **fields}
    response = forge.client.post(f"{PREFIX}/sessions/{session_id}/notifications", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _spoken(forge, notification_id: str, **kwargs: Any):
    return forge.client.put(f"{PREFIX}/notifications/{notification_id}/spoken", **kwargs)


class _Events:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def publish(self, event: Any) -> None:
        self.events.append(event)


async def test_the_first_report_is_stored_served_and_broadcast() -> None:
    forge = build_forge_app()
    session = await forge.session(owner=DEV)
    item = _submit(forge, session.id, "m1", speak=SPEAK)
    events = _Events()  # only what the report sends
    forge.notifications._broadcaster = events
    assert item["spoken_at"] is None

    first = _spoken(forge, item["id"])
    assert first.status_code == 200, first.text
    spoken_at = first.json()["spoken_at"]
    assert spoken_at is not None

    # The feed shape carries it, so the app can draw "Spoken 14:02".
    feed = forge.client.get(f"{PREFIX}/notifications").json()["items"]
    assert next(n for n in feed if n["id"] == item["id"])["spoken_at"] == spoken_at
    # Sent again on the live stream with the new field.
    (event,) = events.events
    assert event.data["id"] == item["id"] and event.data["spoken_at"] == spoken_at
    assert forge.notifications.speak_stats.reports == 1


async def test_a_repeat_is_idempotent_and_keeps_the_first_time() -> None:
    forge = build_forge_app()
    session = await forge.session(owner=DEV)
    item = _submit(forge, session.id, "m1", speak=SPEAK)
    events = _Events()  # only what the report sends
    forge.notifications._broadcaster = events
    at = datetime.now(UTC) - timedelta(seconds=1)

    first = _spoken(forge, item["id"], json={"spoken_at": at.isoformat()})
    again = _spoken(forge, item["id"], json={"spoken_at": datetime.now(UTC).isoformat()})

    assert (first.status_code, again.status_code) == (200, 200)
    assert datetime.fromisoformat(first.json()["spoken_at"]) == at
    assert again.json()["spoken_at"] == first.json()["spoken_at"]
    assert len(events.events) == 1  # nothing re-broadcast for a repeat
    stats = forge.notifications.speak_stats
    assert (stats.reports, stats.duplicates) == (1, 1)


async def test_an_unknown_id_is_404() -> None:
    forge = build_forge_app()
    assert _spoken(forge, str(uuid4())).status_code == 404


async def test_another_owners_notification_is_refused_as_missing() -> None:
    forge = build_forge_app()
    theirs = await forge.session("theirs", owner="someone-else")
    item = _submit(forge, theirs.id, "x1", speak=SPEAK)

    response = _spoken(forge, item["id"])

    assert response.status_code == 404
    row = next(n for n in forge.store.notifications.values() if str(n.id) == item["id"])
    assert row.spoken_at is None
    assert forge.notifications.speak_stats.refused == 1


async def test_a_notification_without_speak_is_409() -> None:
    forge = build_forge_app()
    session = await forge.session(owner=DEV)
    item = _submit(forge, session.id, "m1")

    response = _spoken(forge, item["id"])

    assert response.status_code == 409
    assert "carries no speak" in response.text


async def test_a_time_outside_the_notifications_life_is_422() -> None:
    forge = build_forge_app()
    session = await forge.session(owner=DEV)
    item = _submit(forge, session.id, "m1", speak=SPEAK)

    future = _spoken(
        forge, item["id"], json={"spoken_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    )
    past = _spoken(
        forge, item["id"], json={"spoken_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}
    )
    naive = _spoken(forge, item["id"], json={"spoken_at": "2026-12-09T14:02:00"})
    extra = _spoken(forge, item["id"], json={"spoken": True})

    assert (future.status_code, past.status_code) == (422, 422)
    assert "spoken_max_skew_seconds" in future.text
    assert naive.status_code == 422 and extra.status_code == 422
    # Still unspoken: a later good report is the first one.
    assert _spoken(forge, item["id"]).json()["spoken_at"] is not None


async def test_session_credentials_cannot_report() -> None:
    forge = build_forge_app()
    session = await forge.session()
    item = _submit(forge, session.id, "m1", speak=SPEAK)
    credential = await forge.start(session)

    response = _spoken(forge, item["id"], headers=bearer(credential.token))

    assert response.status_code == 403


async def test_speak_text_never_takes_details_or_attachment_content() -> None:
    # Forge stores the speak words exactly as sent: never the details, never a file.
    forge = build_forge_app()
    session = await forge.session(owner=DEV)
    item = _submit(
        forge,
        session.id,
        "m1",
        body="Synthetic body",
        details="Synthetic long details that must never be spoken",
        speak=SPEAK,
    )
    assert item["speak"] == SPEAK
    spoken = _spoken(forge, item["id"]).json()
    assert spoken["speak"] == SPEAK
    assert "details" not in spoken["speak"]["text"]


async def test_the_service_refuses_a_naive_time() -> None:
    forge = build_forge_app()
    session = await forge.session(owner=DEV)
    item = _submit(forge, session.id, "m1", speak=SPEAK)
    principal = Principal(user_id=DEV, email="", tenant_id="", roles=[])
    with pytest.raises(NotificationValidationError, match="timezone"):
        await forge.notifications.mark_spoken(
            principal, UUID(item["id"]), spoken_at=datetime(2026, 12, 9, 14, 2)
        )


async def test_a_concurrent_report_that_won_is_answered() -> None:
    forge = build_forge_app()
    session = await forge.session(owner=DEV)
    item = _submit(forge, session.id, "m1", speak=SPEAK)
    repository = forge.store.feed
    real = repository.mark_spoken

    async def lost_race(owner_id, notification_id, *, spoken_at):
        # Another report stored its time between the read and this update.
        await real(owner_id, notification_id, spoken_at=spoken_at)
        return None

    repository.mark_spoken = lost_race
    response = _spoken(forge, item["id"])

    assert response.status_code == 200
    assert response.json()["spoken_at"] is not None
    assert forge.notifications.speak_stats.duplicates == 1
