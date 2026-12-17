from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.api.v1.endpoints.users import (
    current_step_week_start,
    get_daily_steps,
    get_my_notifications,
    get_unread_notifications_count,
    read_user_avatar,
    sync_daily_steps,
)
from app.main import app, no_cache_for_js
from app.models.notifications import NotificationType
from app.models.subscriptions import SubscriptionStatus
from app.models.users import RoleEnum
from app.schemas.users import StepSync


def _fake_request(path: str, query_string: bytes = b"") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "query_string": query_string,
            "headers": [],
        }
    )


class RailwayOptimizationsTest(IsolatedAsyncioTestCase):
    def test_gzip_middleware_enabled_and_js_allows_revalidation(self):
        self.assertTrue(
            any(m.cls is GZipMiddleware for m in app.user_middleware),
            "GZipMiddleware should be registered on FastAPI app",
        )

    async def test_no_cache_middleware_uses_etag_revalidation_without_no_store(self):
        req = _fake_request("/main.dart.js")
        async def call_next(_):
            return Response("console.log(1)")

        res = await no_cache_for_js(req, call_next)
        self.assertEqual(res.headers.get("Cache-Control"), "no-cache, must-revalidate")
        self.assertNotIn("no-store", res.headers.get("Cache-Control", ""))

    async def test_avatar_cache_control_uses_immutable_when_versioned(self):
        user = SimpleNamespace(id=1, avatar_data="AQID", avatar_content_type="image/png")
        db = AsyncMock()
        db.get = AsyncMock(return_value=user)

        versioned_res = await read_user_avatar(1, _fake_request("/api/v1/users/1/avatar", b"v=abc"), db)
        self.assertEqual(versioned_res.headers.get("Cache-Control"), "public, max-age=86400, immutable")

        unversioned_res = await read_user_avatar(1, _fake_request("/api/v1/users/1/avatar"), db)
        self.assertEqual(unversioned_res.headers.get("Cache-Control"), "no-cache, must-revalidate")

    async def test_step_sync_purges_previous_weeks_and_ignores_old_dates(self):
        current_week = current_step_week_start()
        previous_week = current_week - timedelta(days=7)
        user = SimpleNamespace(id=42)

        db = AsyncMock()
        db.execute = AsyncMock()
        db.commit = AsyncMock()

        with patch(
            "app.api.v1.endpoints.users.read_step_week",
            new=AsyncMock(return_value={current_week.isoformat(): 500}),
        ) as read_mock:
            payload = StepSync(
                week_start=current_week,
                totals={previous_week: 900, current_week: 500},
            )
            result = await sync_daily_steps(payload, current_user=user, db=db)

        self.assertEqual(result, {current_week.isoformat(): 500})
        # First execute is purge DELETE, second is upsert INSERT (only current week).
        self.assertEqual(db.execute.await_count, 2)
        read_mock.assert_awaited_once_with(db, 42, current_week)

        db_get = AsyncMock()
        db_get.execute = AsyncMock()
        db_get.commit = AsyncMock()
        old_result = await get_daily_steps(week_start=previous_week, current_user=user, db=db_get)
        self.assertEqual(old_result, {})

    async def test_notifications_omit_heavy_base64_and_expose_unread_count(self):
        admin_user = SimpleNamespace(id=1, role=RoleEnum.ADMIN)
        notif_reg = SimpleNamespace(
            id=10,
            type=NotificationType.DOCTOR_REGISTERED,
            title="Nuevo médico",
            message="Solicitud",
            is_read=False,
            action_url="doctor_registration:99",
            created_at=datetime.now(timezone.utc),
        )
        notif_pay = SimpleNamespace(
            id=11,
            type=NotificationType.NEW_SUBSCRIPTION,
            title="Nuevo pago",
            message="Pago pendiente",
            is_read=False,
            action_url="approve_subscription:77",
            created_at=datetime.now(timezone.utc),
        )

        notif_result = MagicMock()
        notif_result.scalars.return_value.all.return_value = [notif_reg, notif_pay]

        doc_row = SimpleNamespace(
            first_name="Ana",
            last_name="Pérez",
            identity_document="V12345678",
            medical_license_number="MPPS-123456",
            medical_license_certificate_mime_type="image/png",
            has_certificate=True,
        )
        doc_result = MagicMock()
        doc_result.first.return_value = doc_row

        sub_row = SimpleNamespace(
            id=77,
            doctor_id=5,
            clinic_id=None,
            plan=SimpleNamespace(value="basic"),
            status=SubscriptionStatus.PENDING_APPROVAL,
            reference_number="1234",
            amount_bs=150.0,
            has_screenshot=True,
        )
        sub_result = MagicMock()
        sub_result.first.return_value = sub_row

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=[notif_result, doc_result, sub_result])
        db.scalar = AsyncMock(return_value=99)
        db.get = AsyncMock(
            return_value=SimpleNamespace(first_name="Ana", last_name="Pérez", gender="Femenino")
        )

        items = await get_my_notifications(limit=50, current_user=admin_user, db=db)
        self.assertEqual(len(items), 2)
        self.assertNotIn("certificate_base64", items[0]["doctor_registration_details"])
        self.assertTrue(items[0]["doctor_registration_details"]["has_certificate"])
        self.assertEqual(items[0]["doctor_registration_details"]["doctor_user_id"], 99)
        self.assertNotIn("screenshot_base64", items[1]["payment_details"])
        self.assertTrue(items[1]["payment_details"]["has_screenshot"])

        db_count = AsyncMock()
        db_count.scalar = AsyncMock(return_value=4)
        unread = await get_unread_notifications_count(current_user=admin_user, db=db_count)
        self.assertEqual(unread, {"count": 4})
