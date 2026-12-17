from fastapi import APIRouter, Depends, HTTPException, Query, status, Response, Request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import base64
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from app.core.database import get_db
from app.models.users import DailyStepCount, User, RoleEnum as DatabaseRoleEnum
from app.schemas.users import PasswordChange, StepSync, UserResponse, UserUpdate

# ... (the rest is unchanged below, but the import was at line 6, I should replace line 6)
from app.api.v1.endpoints.auth import router as auth_router # just to import something if needed, but we'll use Depends
from jose import jwt, JWTError
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel, EmailStr
import html
import os
from app.core.demographics import local_today
from app.core.security import SECRET_KEY, ALGORITHM, verify_password, get_password_hash

router = APIRouter()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


class AccountDeletionRequest(BaseModel):
    email: EmailStr


@router.post("/account-deletion-request")
async def request_account_deletion(payload: AccountDeletionRequest):
    """Accept a public account deletion request without revealing account status."""
    if not os.getenv("RESEND_API_KEY"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="El formulario no está disponible temporalmente. Escribe a saludnowsite@gmail.com.",
        )

    safe_email = html.escape(str(payload.email).strip())
    message = f"""<p>Se recibió una solicitud externa de eliminación de cuenta.</p>
    <p><strong>Correo indicado:</strong> {safe_email}</p>
    <p>Verifica la identidad del titular antes de tramitar la eliminación o anonimización de sus datos.</p>"""
    try:
        from app.services.email import send_email
        await send_email(
            "saludnowsite@gmail.com",
            "Solicitud de eliminación de cuenta · Salud Now",
            message,
        )
    except Exception:
        import logging
        logging.getLogger("uvicorn.error").exception(
            "No se pudo enviar la solicitud de eliminación de cuenta"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No se pudo enviar la solicitud. Inténtalo más tarde o escribe a saludnowsite@gmail.com.",
        )

    return {
        "message": "Solicitud recibida. Te contactaremos para verificarla.",
    }


async def _recover_legacy_appointment_action(notification, user: User, db: AsyncSession) -> str | None:
    """Recover an unambiguous appointment link for older notification rows."""
    import re
    from datetime import date, datetime
    from app.models.appointments import Appointment, AppointmentStatus
    from app.models.notifications import NotificationType
    from app.models.patients import Patient

    message = notification.message or ""
    turn_match = re.search(r"turno\s*#\s*(\d+)", message, re.IGNORECASE)
    date_match = re.search(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\b", message)
    if not turn_match or not date_match:
        return None
    raw_date = date_match.group(1)
    try:
        appt_date = (date.fromisoformat(raw_date) if "-" in raw_date
                     else datetime.strptime(raw_date, "%d/%m/%Y").date())
    except ValueError:
        return None

    query = select(Appointment).where(
        Appointment.appointment_date == appt_date,
        Appointment.turn_number == int(turn_match.group(1)),
    )
    if user.role in (DatabaseRoleEnum.DOCTOR, DatabaseRoleEnum.ASSISTANT):
        doctor_id = user.linked_doctor_id
        if user.role == DatabaseRoleEnum.DOCTOR:
            from app.models.doctors import Doctor
            doctor_id = await db.scalar(select(Doctor.id).where(Doctor.user_id == user.id))
        if not doctor_id:
            return None
        query = query.where(Appointment.doctor_id == doctor_id)
    elif user.role == DatabaseRoleEnum.PATIENT:
        patient_id = await db.scalar(select(Patient.id).where(Patient.user_id == user.id))
        if not patient_id:
            return None
        query = query.where(Appointment.patient_id == patient_id)
    else:
        return None

    if notification.type == NotificationType.APPOINTMENT_CANCELLED:
        query = query.where(Appointment.status == AppointmentStatus.CANCELLED)
        matches = list((await db.scalars(query.order_by(Appointment.id.desc()).limit(2))).all())
    else:
        active_query = query.where(Appointment.status != AppointmentStatus.CANCELLED)
        matches = list((await db.scalars(active_query.order_by(Appointment.id.desc()).limit(2))).all())
        if not matches:
            cancelled_query = query.where(Appointment.status == AppointmentStatus.CANCELLED)
            matches = list((await db.scalars(cancelled_query.order_by(Appointment.id.desc()).limit(2))).all())
    if len(matches) != 1:
        return None
    return f"appointment:{matches[0].id}"

async def get_current_user(request: Request, token: str = Depends(oauth2_scheme), db: AsyncSession = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: str = payload.get("id")
        if user_id is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
        
    query = select(User).where(User.id == int(user_id))
    result = await db.execute(query)
    user = result.scalars().first()
    if user is None:
        raise credentials_exception
    if user.session_token is not None and payload.get("sid") != user.session_token:
        raise credentials_exception

    if getattr(user, "is_blocked", False):
        req_path = request.url.path
        allowed_blocked = (
            req_path == "/api/v1/users/me"
            or req_path.startswith("/api/v1/support")
            or req_path.startswith("/api/v1/auth")
        )
        if not allowed_blocked:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tu cuenta ha sido bloqueada por incumplimiento de las normas.",
            )

    restricted = False
    reason_detail = "Tu suscripción ha vencido. Renueva tu plan para habilitar el acceso a tus servicios."
    if user.role == DatabaseRoleEnum.CLINIC:
        from app.models.clinics import Clinic
        clinic_id = await db.scalar(select(Clinic.id).where(Clinic.user_id == user.id))
        from app.core.clinic_access import active_clinic_subscription
        if not clinic_id or not await active_clinic_subscription(db, clinic_id):
            restricted = True
            reason_detail = "La clínica debe tener un plan activo para habilitar el acceso a sus servicios."
    elif user.role in (DatabaseRoleEnum.DOCTOR, DatabaseRoleEnum.ASSISTANT):
        from app.models.doctors import Doctor
        if user.role == DatabaseRoleEnum.DOCTOR:
            doctor = await db.scalar(select(Doctor).where(Doctor.user_id == user.id))
        else:
            doctor = await db.get(Doctor, user.linked_doctor_id) if user.linked_doctor_id else None
        if doctor:
            if doctor.clinic_join_status == "pending":
                restricted = True
                reason_detail = "La solicitud de afiliación a la clínica está pendiente de aprobación."
            elif doctor.clinic_id:
                from app.core.clinic_access import active_clinic_subscription
                clinic_has_active_plan = bool(await active_clinic_subscription(db, doctor.clinic_id))
                if not clinic_has_active_plan:
                    restricted = True
                    reason_detail = "La clínica debe tener un plan activo para habilitar el acceso a tus servicios."
            else:
                # Independent doctor: verify they have an active or grace period subscription
                from app.models.subscriptions import Subscription, SubscriptionStatus
                from app.core.subscription_service import GRACE_PERIOD_DAYS
                now_utc = datetime.now(timezone.utc)
                grace_cutoff = now_utc - timedelta(days=GRACE_PERIOD_DAYS)
                active_sub = await db.scalar(
                    select(Subscription.id).where(
                        Subscription.doctor_id == doctor.id,
                        Subscription.status.in_([SubscriptionStatus.ACTIVE, SubscriptionStatus.GRACE_PERIOD]),
                        Subscription.grace_end_date > now_utc,
                        Subscription.end_date > grace_cutoff,
                    ).limit(1)
                )
                if not active_sub:
                    restricted = True
                    reason_detail = "Tu suscripción ha expirado. Renueva tu plan para habilitar el acceso al sistema."

    if restricted:
        request_path = request.url.path
        allowed = (
            request_path == "/api/v1/users/me"
            or request_path.startswith("/api/v1/subscriptions")
            or request_path == "/api/v1/doctors/me"
            or request_path == "/api/v1/clinics/me"
            or request_path.startswith("/api/v1/support")
            or request_path.startswith("/api/v1/auth")
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=reason_detail,
            )
    return user

@router.get("/me", response_model=UserResponse)
async def read_users_me(current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    data = UserResponse.model_validate(current_user).model_dump()
    if current_user.role == DatabaseRoleEnum.ASSISTANT and current_user.linked_doctor_id:
        from app.models.doctors import Doctor
        doctor = await db.get(Doctor, current_user.linked_doctor_id)
        doctor_user = await db.get(User, doctor.user_id) if doctor else None
        if doctor_user:
            prefix = "Dra." if doctor_user.gender in ("Femenino", "Femenina") else "Dr."
            data["assistant_doctor_name"] = f"{prefix} {doctor_user.first_name} {doctor_user.last_name}".strip()
    return data

@router.get("/{user_id}/avatar")
async def read_user_avatar(
    user_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = await db.get(User, user_id)
    if not user or not user.avatar_data:
        raise HTTPException(status_code=404, detail="Avatar not found")
    cache_control = (
        "public, max-age=86400, immutable"
        if request.query_params.get("v")
        else "no-cache, must-revalidate"
    )
    return Response(
        content=base64.b64decode(user.avatar_data),
        media_type=user.avatar_content_type or "image/jpeg",
        headers={
            "Cache-Control": cache_control,
        },
    )

@router.put("/me", response_model=UserResponse)
async def update_users_me(
    user_in: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    update_data = user_in.model_dump(exclude_unset=True)
    new_fcm_token = update_data.get("fcm_token")
    if new_fcm_token:
        await db.execute(
            update(User)
            .where(User.id != current_user.id, User.fcm_token == new_fcm_token)
            .values(fcm_token=None)
        )
    avatar_url = update_data.get("avatar_url")
    if isinstance(avatar_url, str) and avatar_url.startswith("preset:"):
        parts = avatar_url.split(":")
        role = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
        expected_role = "patient" if role == "admin" else role
        # Each avatar sheet in AvatarCatalog has 6 columns and 3 rows.
        preset_indices = {str(index) for index in range(18)}
        if (
            len(parts) != 3
            or parts[1] != expected_role
            or parts[2] not in preset_indices
        ):
            raise HTTPException(status_code=400, detail="El avatar no corresponde a tu tipo de cuenta.")
    for field, value in update_data.items():
        setattr(current_user, field, value)
        
    db.add(current_user)
    await db.commit()
    await db.refresh(current_user)
    return current_user

def current_step_week_start() -> date:
    today = local_today()
    return today - timedelta(days=today.weekday())


async def purge_previous_step_weeks(db: AsyncSession, user_id: int, week_start: date) -> None:
    await db.execute(
        delete(DailyStepCount).where(
            DailyStepCount.user_id == user_id,
            DailyStepCount.day < week_start,
        )
    )


async def read_step_week(db: AsyncSession, user_id: int, week_start: date) -> dict[str, int]:
    totals = await db.execute(
        select(DailyStepCount.day, DailyStepCount.steps).where(
            DailyStepCount.user_id == user_id,
            DailyStepCount.day >= week_start,
            DailyStepCount.day <= week_start + timedelta(days=6),
        )
    )
    return {day.isoformat(): steps for day, steps in totals}


def validate_step_week(week_start: date) -> None:
    if week_start.weekday() != 0 or week_start > date.max - timedelta(days=6):
        raise HTTPException(status_code=422, detail="La semana debe comenzar un lunes.")


@router.get("/me/steps")
async def get_daily_steps(
    week_start: date | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    current_week = current_step_week_start()
    if week_start is not None:
        validate_step_week(week_start)
    await purge_previous_step_weeks(db, current_user.id, current_week)
    await db.commit()
    if week_start is not None and week_start != current_week:
        return {}
    return await read_step_week(db, current_user.id, current_week)


@router.put("/me/steps")
async def sync_daily_steps(
    payload: StepSync,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    validate_step_week(payload.week_start)
    current_week = current_step_week_start()
    week_end = current_week + timedelta(days=6)
    await purge_previous_step_weeks(db, current_user.id, current_week)
    current_week_totals = {
        day: steps
        for day, steps in sorted(payload.totals.items())
        if current_week <= day <= week_end
    }
    if current_week_totals:
        insert_totals = insert(DailyStepCount).values([
            {"user_id": current_user.id, "day": day, "steps": steps}
            for day, steps in current_week_totals.items()
        ])
        await db.execute(insert_totals.on_conflict_do_update(
            index_elements=[DailyStepCount.user_id, DailyStepCount.day],
            set_={"steps": func.greatest(DailyStepCount.steps, insert_totals.excluded.steps)},
        ))
    result = await read_step_week(db, current_user.id, current_week)
    await db.commit()
    return result


@router.put("/me/password")
async def update_password_me(
    pwd_in: PasswordChange,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if not verify_password(pwd_in.current_password, current_user.hashed_password):
        # Temp support for plaintext password like login
        if pwd_in.current_password != current_user.hashed_password:
            raise HTTPException(status_code=400, detail="Contraseña actual incorrecta")
            
    current_user.hashed_password = get_password_hash(pwd_in.new_password)
    db.add(current_user)
    await db.commit()
    return {"message": "Contraseña actualizada exitosamente"}

@router.delete("/me")
async def delete_my_account(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Permanently remove the account and its user-owned records."""
    from app.models.appointments import Appointment
    from app.models.clinics import Clinic
    from app.models.direct_conversations import DirectConversation, DirectMessage
    from app.models.doctors import Availability, Doctor
    from app.models.notifications import Notification
    from app.models.password_reset import PasswordResetToken
    from app.models.patients import Patient
    from app.models.subscriptions import Subscription
    from app.models.support import SupportTicket, TicketMessage

    user_id = current_user.id
    try:
        patient = await db.scalar(select(Patient).where(Patient.user_id == user_id))
        doctor = await db.scalar(select(Doctor).where(Doctor.user_id == user_id))
        clinic = await db.scalar(select(Clinic).where(Clinic.user_id == user_id))

        # Remove appointment and conversation data tied to this patient's profile.
        if patient:
            patient_conversations = select(DirectConversation.id).where(
                DirectConversation.patient_id == patient.id
            )
            await db.execute(
                delete(DirectMessage).where(
                    DirectMessage.conversation_id.in_(patient_conversations)
                )
            )
            await db.execute(
                delete(DirectConversation).where(
                    DirectConversation.patient_id == patient.id
                )
            )
            await db.execute(
                delete(Appointment).where(Appointment.patient_id == patient.id)
            )
            await db.delete(patient)

        # Remove the doctor's schedule, appointments, subscription proofs and chats.
        if doctor:
            doctor_conversations = select(DirectConversation.id).where(
                DirectConversation.doctor_id == doctor.id
            )
            await db.execute(
                delete(DirectMessage).where(
                    DirectMessage.conversation_id.in_(doctor_conversations)
                )
            )
            await db.execute(
                delete(DirectConversation).where(
                    DirectConversation.doctor_id == doctor.id
                )
            )
            await db.execute(
                delete(Appointment).where(Appointment.doctor_id == doctor.id)
            )
            await db.execute(
                delete(Availability).where(Availability.doctor_id == doctor.id)
            )
            await db.execute(
                delete(Subscription).where(Subscription.doctor_id == doctor.id)
            )
            # Assistant accounts belong to their own users; detach them instead
            # of deleting those accounts when their doctor leaves.
            await db.execute(
                update(User)
                .where(User.linked_doctor_id == doctor.id)
                .values(linked_doctor_id=None)
            )
            await db.delete(doctor)

        if clinic:
            # Doctors keep their accounts but lose their links to the deleted clinic.
            await db.execute(
                update(Doctor)
                .where(
                    or_(
                        Doctor.clinic_id == clinic.id,
                        Doctor.requested_clinic_id == clinic.id,
                    )
                )
                .values(
                    clinic_id=None,
                    requested_clinic_id=None,
                    clinic_join_status=None,
                )
            )
            await db.execute(
                delete(Subscription).where(Subscription.clinic_id == clinic.id)
            )
            await db.delete(clinic)

        # Remove messages authored by this account, including in shared threads,
        # and retain other users' conversations where possible.
        await db.execute(
            delete(DirectMessage).where(DirectMessage.sender_user_id == user_id)
        )
        await db.execute(
            update(DirectConversation)
            .where(DirectConversation.assistant_user_id == user_id)
            .values(assistant_user_id=None)
        )

        owned_ticket_ids = select(SupportTicket.id).where(
            SupportTicket.user_id == user_id
        )
        await db.execute(
            delete(TicketMessage).where(
                or_(
                    TicketMessage.sender_id == user_id,
                    TicketMessage.ticket_id.in_(owned_ticket_ids),
                )
            )
        )
        await db.execute(
            delete(SupportTicket).where(SupportTicket.user_id == user_id)
        )
        await db.execute(delete(Notification).where(Notification.user_id == user_id))
        await db.execute(
            delete(PasswordResetToken).where(PasswordResetToken.user_id == user_id)
        )

        await db.delete(current_user)
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return {"message": "Cuenta y datos asociados eliminados"}

@router.get("/bcv-rate")
async def get_bcv_rate(db: AsyncSession = Depends(get_db)):
    from app.models.exchange_rate import ExchangeRate
    result = await db.execute(select(ExchangeRate).where(ExchangeRate.moneda_origen == 'USD', ExchangeRate.moneda_destino == 'VES'))
    rate = result.scalar_one_or_none()
    return {"rate": rate.tasa if rate else 36.5}

@router.get("/me/notifications")
@router.get("/me/notifications/unread-count")
async def get_unread_notifications_count(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.models.notifications import Notification
    count = await db.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == current_user.id,
            Notification.is_read == False,
        )
    )
    return {"count": int(count or 0)}


@router.get("/me/notifications")
async def get_my_notifications(
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    from app.models.notifications import Notification, NotificationType
    from app.models.subscriptions import Subscription
    from app.models.doctors import Doctor
    query = (
        select(Notification)
        .where(Notification.user_id == current_user.id)
        .order_by(Notification.created_at.desc())
        .limit(limit)
    )
    result = await db.execute(query)
    notifications = result.scalars().all()
    
    out = []
    recovered_legacy_links = False
    for n in notifications:
        if (
            not n.action_url
            and n.type in (
                NotificationType.APPOINTMENT_CREATED,
                NotificationType.APPOINTMENT_CANCELLED,
                NotificationType.RENEWAL_REMINDER,
            )
        ):
            recovered_action = await _recover_legacy_appointment_action(
                n, current_user, db
            )
            if recovered_action:
                n.action_url = recovered_action
                recovered_legacy_links = True
        data = {
            "id": n.id,
            "type": n.type.value,
            "title": n.title,
            "message": n.message,
            "is_read": n.is_read,
            "action_url": n.action_url,
            "created_at": (
                n.created_at.replace(tzinfo=timezone.utc)
                if n.created_at.tzinfo is None
                else n.created_at
            ).astimezone(ZoneInfo("America/Caracas")).isoformat(),
            "payment_details": None
        }

        if (
            current_user.role == DatabaseRoleEnum.ADMIN
            and n.type == NotificationType.DOCTOR_REGISTERED
            and n.action_url
            and n.action_url.startswith("doctor_registration:")
        ):
            try:
                registered_user_id = int(n.action_url.split(":", 1)[1])
            except (ValueError, IndexError):
                registered_user_id = None
            if registered_user_id is not None:
                doctor_row = (await db.execute(
                    select(
                        User.first_name,
                        User.last_name,
                        User.identity_document,
                        Doctor.medical_license_number,
                        Doctor.medical_license_certificate_mime_type,
                        (
                            Doctor.medical_license_certificate_base64.is_not(None)
                            & (Doctor.medical_license_certificate_base64 != "")
                        ).label("has_certificate"),
                    )
                    .join(Doctor, Doctor.user_id == User.id)
                    .where(User.id == registered_user_id)
                )).first()
                if doctor_row:
                    data["doctor_registration_details"] = {
                        "doctor_user_id": registered_user_id,
                        "doctor_name": f"{doctor_row.first_name} {doctor_row.last_name}".strip(),
                        "identity_document": doctor_row.identity_document,
                        "medical_license_number": doctor_row.medical_license_number,
                        "has_certificate": bool(doctor_row.has_certificate),
                        "certificate_mime_type": doctor_row.medical_license_certificate_mime_type,
                    }
        
        if n.action_url and n.action_url.startswith("approve_subscription:"):
            sub_id = int(n.action_url.split(":")[1])
            sub_row = (await db.execute(
                select(
                    Subscription.id,
                    Subscription.doctor_id,
                    Subscription.clinic_id,
                    Subscription.plan,
                    Subscription.status,
                    Subscription.reference_number,
                    Subscription.amount_bs,
                    (
                        Subscription.screenshot_base64.is_not(None)
                        & (Subscription.screenshot_base64 != "")
                    ).label("has_screenshot"),
                ).where(Subscription.id == sub_id)
            )).first()
            from app.models.subscriptions import SubscriptionStatus
            if sub_row:
                owner_name = "Usuario"
                entity_kind = "doctor"
                if sub_row.doctor_id:
                    doctor_user_id = await db.scalar(
                        select(Doctor.user_id).where(Doctor.id == sub_row.doctor_id)
                    )
                    owner = await db.get(User, doctor_user_id) if doctor_user_id else None
                    if owner:
                        owner_name = f"{'Dra.' if owner.gender in ['Femenino', 'Femenina'] else 'Dr.'} {owner.first_name} {owner.last_name}"
                elif sub_row.clinic_id:
                    from app.models.clinics import Clinic
                    clinic_user_id = await db.scalar(
                        select(Clinic.user_id).where(Clinic.id == sub_row.clinic_id)
                    )
                    owner = await db.get(User, clinic_user_id) if clinic_user_id else None
                    entity_kind = "clinic"
                    if owner:
                        owner_name = f"{owner.first_name} {owner.last_name}"
                if n.title == "Pago Aprobado":
                    payment_decision = "approved"
                elif n.title == "Pago Rechazado":
                    payment_decision = "rejected"
                elif sub_row.status == SubscriptionStatus.PENDING_APPROVAL:
                    payment_decision = "pending"
                else:
                    # Preserve the payment decision even if a later plan replaces
                    # this subscription and changes its current status to cancelled.
                    payment_decision = "approved" if sub_row.status in (
                        SubscriptionStatus.ACTIVE,
                        SubscriptionStatus.EXPIRED,
                        SubscriptionStatus.GRACE_PERIOD,
                    ) else "rejected"

                data["payment_details"] = {
                    "sub_id": sub_row.id,
                    "owner_name": owner_name,
                    "entity_kind": entity_kind,
                    "plan": sub_row.plan.value,
                    "status": payment_decision,
                    "reference_number": sub_row.reference_number,
                    "amount_bs": sub_row.amount_bs,
                    "has_screenshot": bool(sub_row.has_screenshot),
                }
        out.append(data)

    if recovered_legacy_links:
        await db.commit()
        
    return out

@router.post("/me/notifications/read")
async def mark_notifications_as_read(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    from app.models.notifications import Notification
    await db.execute(
        update(Notification)
        .where(Notification.user_id == current_user.id)
        .where(Notification.is_read == False)
        .values(is_read=True)
    )
    await db.commit()
    return {"status": "ok"}


@router.delete("/me/notifications")
async def delete_my_notifications(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.models.notifications import Notification

    result = await db.execute(
        delete(Notification).where(Notification.user_id == current_user.id)
    )
    await db.commit()
    return {"status": "ok", "deleted": result.rowcount or 0}


@router.post("/me/notifications/test-push")
async def test_push_notification(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    import firebase_admin
    from app.core.firebase import send_push_notification
    from app.models.notifications import Notification, NotificationType

    if not firebase_admin._apps:
        return {
            "status": "error",
            "firebase_initialized": False,
            "has_token": bool(current_user.fcm_token),
            "detail": "Firebase Admin SDK no está inicializado en Railway. Verifica que la variable FIREBASE_CREDENTIALS_BASE64 esté configurada correctamente en Railway y que el servicio haya terminado de desplegar.",
        }

    if not current_user.fcm_token:
        return {
            "status": "error",
            "firebase_initialized": True,
            "has_token": False,
            "detail": "Tu usuario no tiene un fcm_token registrado en la base de datos. Abre la app en tu teléfono (APK) e inicia sesión para que el teléfono envíe su token al servidor.",
        }

    sent = send_push_notification(
        token=current_user.fcm_token,
        title="🔔 Notificación de Prueba",
        body="¡Excelente! Las notificaciones Push de Salud Now están funcionando al 100% en tu teléfono.",
        data={"action_url": "test"},
    )

    # También guardamos la notificación en el historial interno
    notif = Notification(
        user_id=current_user.id,
        type=NotificationType.RENEWAL_REMINDER,
        title="🔔 Notificación de Prueba",
        message="¡Excelente! Las notificaciones Push de Salud Now están funcionando al 100% en tu teléfono.",
    )
    db.add(notif)
    await db.commit()

    return {
        "status": "ok" if sent else "failed",
        "firebase_initialized": True,
        "has_token": True,
        "sent": sent,
        "detail": (
            "Notificación push enviada con éxito al teléfono."
            if sent
            else "Firebase no pudo entregar el mensaje al token del dispositivo (token posiblemente vencido o inválido)."
        ),
    }


@router.post("/me/notifications/water-reminder")
async def trigger_water_reminder(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.models.notifications import Notification, NotificationType

    notif = Notification(
        user_id=current_user.id,
        type=NotificationType.WATER_REMINDER,
        title="💧 Momento de hidratarte",
        message="Toma un vaso de agua (250 ml) para mantener tu cuerpo hidratado y saludable.",
        action_url="/health",
    )
    db.add(notif)
    await db.commit()
    await db.refresh(notif)

    return {
        "status": "ok",
        "notification_id": notif.id,
        "has_token": bool(current_user.fcm_token),
    }


