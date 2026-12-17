from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from app.api.v1.router import api_router
import os

from contextlib import asynccontextmanager
from app.core.database import engine
from sqlalchemy import text

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

CARACAS = ZoneInfo("America/Caracas")

async def bcv_updater_loop():
    while True:
        try:
            now = datetime.now(CARACAS)
            from app.tasks.bcv_scraper import activate_due_rate, update_db_with_rate
            await activate_due_rate(now.date())

            if now.weekday() < 5 and 8 <= now.hour < 22:
                await update_db_with_rate()

            # Wake at midnight to activate a due publication, even after a
            # weekend or holiday. Scraping itself remains limited to weekdays.
            next_midnight = (now + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            next_poll = now.replace(hour=8, minute=0, second=0, microsecond=0)
            if now.weekday() < 5 and now.hour < 8:
                pass
            elif now.weekday() < 5 and 8 <= now.hour < 22:
                next_poll = now + timedelta(hours=1)
            else:
                next_poll += timedelta(days=1)
                while next_poll.weekday() >= 5:
                    next_poll += timedelta(days=1)
            next_check = min(next_midnight, next_poll)
            await asyncio.sleep(max(1, (next_check - now).total_seconds()))
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"Error en tarea programada de BCV: {e}")
            await asyncio.sleep(300)  # Retry in five minutes to avoid missing midnight activation


async def appointment_history_cleanup_loop():
    while True:
        try:
            from app.core.demographics import local_today
            today = local_today()
            current_monday = today - timedelta(days=today.weekday())
            async with engine.begin() as conn:
                await conn.execute(text("""
                    DELETE FROM appointments
                    WHERE status IN ('CANCELLED', 'COMPLETED')
                      AND appointment_date < CURRENT_DATE - INTERVAL '2 months'
                """))
                await conn.execute(
                    text("DELETE FROM daily_step_counts WHERE day < :current_monday"),
                    {"current_monday": current_monday},
                )
            await asyncio.sleep(24 * 60 * 60)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"Appointment history cleanup failed: {e}")
            await asyncio.sleep(3600)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Commit these migrations independently of the remaining startup migrations.
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS blood_type VARCHAR(3);"))
        await conn.execute(text(
            "ALTER TABLE IF EXISTS doctors ADD COLUMN IF NOT EXISTS exam_delivery_fee NUMERIC(12,2), "
            "ADD COLUMN IF NOT EXISTS wound_care_fee NUMERIC(12,2), "
            "ADD COLUMN IF NOT EXISTS appointment_offer JSON;"
        ))
        await conn.execute(text("ALTER TABLE IF EXISTS appointments ADD COLUMN IF NOT EXISTS price JSON;"))

    # Migration on startup
    try:
        async with engine.begin() as conn:
            from app.models.support import SupportTicket, TicketMessage
            from app.models.base import Base
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS clinic_ratings (
                    id SERIAL PRIMARY KEY,
                    clinic_id INTEGER NOT NULL REFERENCES clinics(id) ON DELETE CASCADE,
                    patient_id INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
                    rating SMALLINT NOT NULL CHECK (rating >= 1 AND rating <= 5),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CONSTRAINT uq_clinic_rating_patient UNIQUE (clinic_id, patient_id)
                );
            """))
            await conn.execute(text("ALTER TABLE tasas_de_cambio ADD COLUMN IF NOT EXISTS fecha_vigencia DATE;"))
            await conn.execute(text("ALTER TABLE tasas_de_cambio ADD COLUMN IF NOT EXISTS tasa_pendiente NUMERIC(10, 4);"))
            await conn.execute(text("ALTER TABLE tasas_de_cambio ADD COLUMN IF NOT EXISTS fecha_vigencia_pendiente DATE;"))
            await conn.execute(text("ALTER TABLE users ALTER COLUMN avatar_url TYPE TEXT;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS fcm_token VARCHAR;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS show_whatsapp BOOLEAN NOT NULL DEFAULT TRUE;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS water_reminder_enabled BOOLEAN NOT NULL DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE users ALTER COLUMN water_reminder_enabled SET DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_water_reminder_date TIMESTAMP WITH TIME ZONE;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS birth_date DATE;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS height_cm NUMERIC(5, 1);"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS weight_kg NUMERIC(5, 1);"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS identity_document VARCHAR(13);"))
            await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_identity_document ON users (identity_document) WHERE identity_document IS NOT NULL;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_weekly_schedule_reminder_date DATE;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_data TEXT;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_content_type VARCHAR(100);"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMP WITH TIME ZONE;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS privacy_accepted_at TIMESTAMP WITH TIME ZONE;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_version VARCHAR(30);"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS privacy_version VARCHAR(30);"))
            await conn.execute(text("ALTER TABLE clinics ADD COLUMN IF NOT EXISTS specialties JSON;"))
            await conn.execute(text("ALTER TABLE clinics ADD COLUMN IF NOT EXISTS contact_phone_2 VARCHAR(20);"))
            await conn.execute(text("ALTER TABLE clinics ADD COLUMN IF NOT EXISTS invite_code VARCHAR(32);"))
            await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_clinics_invite_code ON clinics (invite_code) WHERE invite_code IS NOT NULL;"))
            await conn.execute(text("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS requested_clinic_id INTEGER REFERENCES clinics(id) ON DELETE SET NULL;"))
            await conn.execute(text("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS medical_license_number VARCHAR(60);"))
            await conn.execute(text("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS medical_license_certificate_base64 TEXT;"))
            await conn.execute(text("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS medical_license_certificate_mime_type VARCHAR(100);"))
            await conn.execute(text("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS show_fee_in_ves BOOLEAN NOT NULL DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS clinic_join_status VARCHAR(20);"))
            await conn.execute(text("ALTER TABLE appointments ALTER COLUMN patient_id DROP NOT NULL;"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS patient_first_name VARCHAR(100);"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS patient_last_name VARCHAR(100);"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS patient_phone VARCHAR(30);"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS manual_patient_birth_date DATE;"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS manual_patient_gender VARCHAR(30);"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS appointment_reason VARCHAR(500);"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS booking_source VARCHAR(20) NOT NULL DEFAULT 'online';"))
            await conn.execute(text("ALTER TABLE availabilities ADD COLUMN IF NOT EXISTS slot_duration_minutes INTEGER NOT NULL DEFAULT 30;"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS appointment_start_minutes INTEGER;"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS appointment_duration_minutes INTEGER NOT NULL DEFAULT 30;"))
            await conn.execute(text("UPDATE appointments a SET appointment_start_minutes = (split_part(v.start_time, ':', 1)::INTEGER * 60 + split_part(v.start_time, ':', 2)::INTEGER + (a.turn_number - 1) * 30) FROM availabilities v WHERE v.doctor_id = a.doctor_id AND v.date = a.appointment_date AND a.appointment_start_minutes IS NULL;"))
            await conn.execute(text("ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS deleted_by_user BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS deleted_by_admin BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE ticket_messages ADD COLUMN IF NOT EXISTS is_read BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("DROP INDEX IF EXISTS uq_appointments_active_slot;"))
            await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_appointments_active_start ON appointments (doctor_id, appointment_date, appointment_start_minutes) WHERE status <> 'CANCELLED' AND appointment_start_minutes IS NOT NULL;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_blocked BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS reminder_whatsapp_sent BOOLEAN NOT NULL DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS is_for_dependent BOOLEAN NOT NULL DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS dependent_name VARCHAR(200);"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS dependent_birth_date DATE;"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS dependent_relationship VARCHAR(40);"))
            await conn.execute(text("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS dependent_gender VARCHAR(30);"))
            await conn.execute(text("ALTER TABLE direct_conversations ADD COLUMN IF NOT EXISTS assistant_user_id INTEGER REFERENCES users(id) ON DELETE CASCADE;"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_direct_conversations_assistant_user_id ON direct_conversations (assistant_user_id);"))
            await conn.execute(text("DELETE FROM direct_messages WHERE body = 'Hola, me comunico contigo por tu cita. ¿En qué puedo ayudarte?';"))
    except Exception as e:
        print(f"Migration error (might already be TEXT): {e}")

    # Keep the PostgreSQL notification enum in sync with NotificationType.
    try:
        notification_values = [
            "NEW_SUBSCRIPTION",
            "RENEWAL_REMINDER",
            "GRACE_PERIOD_WARNING",
            "SUBSCRIPTION_REVOKED",
            "SUBSCRIPTION_RENEWED",
            "APPOINTMENT_CREATED",
            "APPOINTMENT_CANCELLED",
            "DOCTOR_REGISTERED",
            "DOCTOR_APPROVED",
            "SUPPORT_MESSAGE",
            "CLINIC_JOIN_REQUEST",
            "CLINIC_JOIN_APPROVED",
            "WATER_REMINDER",
            "HEALTH_REMINDER",
            "new_subscription",
            "renewal_reminder",
            "grace_period_warning",
            "subscription_revoked",
            "subscription_renewed",
            "appointment_created",
            "appointment_cancelled",
            "doctor_registered",
            "doctor_approved",
            "support_message",
            "clinic_join_request",
            "clinic_join_approved",
            "water_reminder",
            "health_reminder",
        ]
        async with engine.begin() as conn:
            for value in notification_values:
                await conn.execute(
                    text(
                        "ALTER TYPE notificationtype "
                        f"ADD VALUE IF NOT EXISTS '{value}'"
                    )
                )
    except Exception as e:
        print(f"Notification enum migration error: {e}")

    # SQLAlchemy persists Python Enum member names (for example, "CLINIC")
    # in PostgreSQL. The legacy clinic migration added the lowercase value,
    # which does not match the value used by the ORM during registration.
    if engine.dialect.name == "postgresql":
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text("ALTER TYPE roleenum ADD VALUE IF NOT EXISTS 'CLINIC'")
                )
        except Exception as e:
            print(f"Role enum migration error: {e}")

        # Keep the database enum aligned with clinic subscription plans. The
        # labels must be committed before /subscriptions/renew inserts a row.
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text("ALTER TYPE subscriptionplan ADD VALUE IF NOT EXISTS 'CLINIC_BASIC'")
                )
                await conn.execute(
                    text("ALTER TYPE subscriptionplan ADD VALUE IF NOT EXISTS 'CLINIC_VIP'")
                )
        except Exception as e:
            print(f"Subscription plan enum migration error: {e}")

    # Auto-migrate subscriptions table
    try:
        async with engine.begin() as conn:
            sub_columns = [
                "clinic_id INTEGER REFERENCES clinics(id)",
                "auto_renew BOOLEAN DEFAULT TRUE",
                "created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()",
                "updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()",
                "reference_number VARCHAR",
                "screenshot_base64 TEXT",
                "amount_bs FLOAT",
            ]
            for col_def in sub_columns:
                try:
                    await conn.execute(text(f"ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS {col_def}"))
                except Exception:
                    pass
            await conn.execute(
                text("ALTER TABLE subscriptions ALTER COLUMN doctor_id DROP NOT NULL")
            )
            print("Subscriptions migration done.")
    except Exception as e:
        print(f"Subscriptions migration error: {e}")

    # Auto-migrate doctors table
    try:
        async with engine.begin() as conn:
            doctors_columns = [
                "clinic_id INTEGER REFERENCES clinics(id) ON DELETE SET NULL",
                "max_patients_per_day INTEGER DEFAULT 5",
                "sponsored_priority INTEGER DEFAULT 99",
                "is_sponsored BOOLEAN DEFAULT FALSE",
                "is_featured BOOLEAN DEFAULT FALSE",
                "is_approved BOOLEAN DEFAULT FALSE",
                "rating FLOAT DEFAULT 0.0",
                "total_reviews INTEGER DEFAULT 0",
                "years_experience INTEGER NOT NULL DEFAULT 0",
                "consultation_fee FLOAT",
                "bio TEXT",
                "clinic_info TEXT",
            ]
            for col_def in doctors_columns:
                try:
                    await conn.execute(text(f"ALTER TABLE doctors ADD COLUMN IF NOT EXISTS {col_def}"))
                except Exception:
                    pass
            await conn.execute(text("""
                INSERT INTO doctor_patient_history (doctor_id, patient_id)
                SELECT DISTINCT doctor_id, patient_id
                FROM appointments
                WHERE status = 'COMPLETED' AND patient_id IS NOT NULL
                ON CONFLICT (doctor_id, patient_id) DO NOTHING
            """))
            print("Doctors migration done.")
    except Exception as e:
        print(f"Doctors migration error: {e}")

    # Startup subscription check & grace period normalization (3 days)
    try:
        from app.core.database import async_session_maker
        from app.core.subscription_service import SubscriptionService
        async with async_session_maker() as session:
            if engine.dialect.name == "postgresql":
                await session.execute(text("""
                    UPDATE subscriptions
                    SET grace_end_date = end_date + INTERVAL '3 days'
                    WHERE grace_end_date > end_date + INTERVAL '3 days';
                """))
                await session.execute(text("""
                    UPDATE subscriptions
                    SET status = 'expired'
                    WHERE status IN ('active', 'grace_period')
                    AND (end_date + INTERVAL '3 days' <= NOW() OR grace_end_date <= NOW());
                """))
                await session.execute(text("""
                    UPDATE doctors
                    SET is_sponsored = FALSE, is_featured = FALSE, sponsored_priority = 99
                    WHERE id NOT IN (
                        SELECT doctor_id FROM subscriptions
                        WHERE status IN ('active', 'grace_period')
                        AND doctor_id IS NOT NULL
                        AND end_date + INTERVAL '3 days' > NOW()
                    )
                    AND clinic_id IS NULL;
                """))
                await session.commit()
            startup_checks = await SubscriptionService.run_all_checks(session)
            print(f"[STARTUP] Chequeo de suscripciones: {startup_checks}")
    except Exception as e:
        print(f"[STARTUP] Error en chequeo de suscripciones: {e}")
        
    # Start background tasks
    bcv_task = asyncio.create_task(bcv_updater_loop())
    from app.tasks.reminders import appointment_reminders_loop
    reminders_task = asyncio.create_task(appointment_reminders_loop())
    history_cleanup_task = asyncio.create_task(appointment_history_cleanup_loop())
    from app.tasks.weekly_schedule_reminders import weekly_schedule_reminder_loop
    weekly_schedule_task = asyncio.create_task(weekly_schedule_reminder_loop())
    from app.tasks.subscription_reminders import subscription_renewal_reminder_loop
    subscription_reminders_task = asyncio.create_task(subscription_renewal_reminder_loop())
    
    yield
    
    # Cleanup on shutdown
    bcv_task.cancel()
    reminders_task.cancel()
    history_cleanup_task.cancel()
    weekly_schedule_task.cancel()
    subscription_reminders_task.cancel()

app = FastAPI(title="MedIA Backend", version="1.0.0", lifespan=lifespan)

from app.core.firebase import init_firebase
init_firebase()

is_production = os.getenv("ENVIRONMENT", "development").lower() in ("production", "prod")

cors_origins_env = os.getenv("ALLOWED_ORIGINS", "")
if cors_origins_env.strip():
    allowed_origins = [o.strip() for o in cors_origins_env.split(",") if o.strip()]
elif is_production:
    # En producción solo se admiten dominios autorizados
    allowed_origins = [
        "https://saludnow.site",
        "https://www.saludnow.site",
    ]
else:
    # Entornos locales / desarrollo
    allowed_origins = [
        "https://saludnow.site",
        "https://www.saludnow.site",
        "http://localhost",
        "http://localhost:3000",
        "http://localhost:8000",
        "http://localhost:8080",
        "http://127.0.0.1",
        "http://127.0.0.1:8000",
    ]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=500)

app.include_router(api_router, prefix="/api/v1")

os.makedirs("uploads/avatars", exist_ok=True)
app.mount("/api/v1/uploads", StaticFiles(directory="uploads"), name="uploads")

# Serve the Flutter shell for public legal URLs so they work when opened
# directly (for example from Google Play) as well as through in-app links.
@app.get("/privacidad", include_in_schema=False)
@app.get("/cookies", include_in_schema=False)
@app.get("/politicas", include_in_schema=False)
@app.get("/terminos", include_in_schema=False)
@app.get("/terminos-y-condiciones", include_in_schema=False)
@app.get("/eliminar-cuenta", include_in_schema=False)
async def legal_page():
    return FileResponse("static/index.html")

# Revalidate Flutter shell/JS files via ETag/Last-Modified without forcing full re-downloads
NO_CACHE_FILES = {"main.dart.js", "flutter_bootstrap.js", "flutter_service_worker.js", "index.html", "manifest.json"}

@app.middleware("http")
async def no_cache_for_js(request, call_next):
    response = await call_next(request)
    path = request.url.path.lstrip("/")
    filename = path.split("/")[-1] if path else ""
    if filename in NO_CACHE_FILES or not filename:
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response

app.mount("/", StaticFiles(directory="static", html=True), name="flutter_web")

from fastapi import Request
from fastapi.responses import JSONResponse
import logging
logger = logging.getLogger("uvicorn.error")

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception(f"Unhandled exception on {request.method} {request.url.path}: {exc}")
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal Server Error"}
    )
