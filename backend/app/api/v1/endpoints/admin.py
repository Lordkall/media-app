from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, func, select, update, or_
from app.core.database import get_db
from app.models.users import User, RoleEnum
from app.models.doctors import Doctor
from app.models.patients import Patient
from app.models.subscriptions import Subscription, SubscriptionStatus, SubscriptionPlan
from app.models.notifications import Notification, NotificationType
from app.models.clinics import Clinic
from app.api.v1.endpoints.users import get_current_user
from app.core.subscription_service import GRACE_PERIOD_DAYS
from typing import List, Dict, Any, Literal
import logging

router = APIRouter()
logger = logging.getLogger(__name__)

def check_admin(user: User):
    if user.role != RoleEnum.ADMIN:
        raise HTTPException(status_code=403, detail="Not authorized. Admin role required.")


async def delete_user_owned_data(db: AsyncSession, user_ids: list[int]):
    """Remove rows that reference these user accounts before deleting the accounts."""
    if not user_ids:
        return

    from app.models.notifications import Notification
    from app.models.password_reset import PasswordResetToken
    from app.models.support import SupportTicket, TicketMessage

    owned_ticket_ids = select(SupportTicket.id).where(
        SupportTicket.user_id.in_(user_ids)
    )
    await db.execute(
        delete(TicketMessage).where(
            (TicketMessage.sender_id.in_(user_ids))
            | (TicketMessage.ticket_id.in_(owned_ticket_ids))
        )
    )
    await db.execute(delete(SupportTicket).where(SupportTicket.user_id.in_(user_ids)))
    await db.execute(delete(Notification).where(Notification.user_id.in_(user_ids)))
    await db.execute(
        delete(PasswordResetToken).where(PasswordResetToken.user_id.in_(user_ids))
    )


@router.delete("/doctors/{doctor_id}")
async def delete_doctor_record(
    doctor_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_admin(current_user)
    doctor = await db.scalar(select(Doctor).where(Doctor.id == doctor_id))
    if not doctor:
        raise HTTPException(status_code=404, detail="Doctor no encontrado")

    from app.models.appointments import Appointment
    from app.models.doctors import Availability

    assistant_ids = list(
        (await db.scalars(select(User.id).where(User.linked_doctor_id == doctor.id))).all()
    )
    user_ids = [doctor.user_id, *assistant_ids]

    await db.execute(delete(Appointment).where(Appointment.doctor_id == doctor.id))
    await db.execute(delete(Availability).where(Availability.doctor_id == doctor.id))
    await db.execute(delete(Subscription).where(Subscription.doctor_id == doctor.id))
    await delete_user_owned_data(db, user_ids)
    await db.execute(
        update(User).where(User.linked_doctor_id == doctor.id).values(linked_doctor_id=None)
    )
    await db.delete(doctor)
    for assistant_id in assistant_ids:
        assistant = await db.get(User, assistant_id)
        if assistant:
            await db.delete(assistant)
    doctor_user = await db.get(User, doctor.user_id)
    if doctor_user:
        await db.delete(doctor_user)

    await db.commit()
    return {"message": "Doctor y sus registros asociados eliminados"}


@router.delete("/clinics/{clinic_id}")
async def delete_clinic_record(
    clinic_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_admin(current_user)
    clinic = await db.scalar(select(Clinic).where(Clinic.id == clinic_id))
    if not clinic:
        raise HTTPException(status_code=404, detail="Clínica no encontrada")

    await db.execute(update(Doctor).where(Doctor.clinic_id == clinic.id).values(clinic_id=None))
    await db.execute(delete(Subscription).where(Subscription.clinic_id == clinic.id))
    await delete_user_owned_data(db, [clinic.user_id])
    await db.delete(clinic)
    clinic_user = await db.get(User, clinic.user_id)
    if clinic_user:
        await db.delete(clinic_user)

    await db.commit()
    return {"message": "Clínica y sus registros asociados eliminados"}


async def sync_doctor_plan_flags(db: AsyncSession, doctor_id: int, plan: SubscriptionPlan):
    doctor = await db.scalar(select(Doctor).where(Doctor.id == doctor_id))
    if doctor:
        doctor.is_sponsored = plan == SubscriptionPlan.SPONSORED
        doctor.is_featured = plan == SubscriptionPlan.FEATURED
        doctor.sponsored_priority = 1 if doctor.is_sponsored else 99

@router.get("/stats")
async def get_admin_stats(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    patients_count = await db.scalar(select(func.count()).select_from(Patient))
    doctors_count = await db.scalar(select(func.count()).select_from(Doctor))
    clinics_count = await db.scalar(select(func.count()).select_from(Clinic))
    subs_count = await db.scalar(
        select(func.count())
        .select_from(Subscription)
        .where(Subscription.status == SubscriptionStatus.ACTIVE)
    )

    from app.core.demographics import calculate_age, age_range, gender_bucket, empty_age_ranges, empty_gender_counts, local_today
    today = local_today()
    patient_demographics = (await db.execute(
        select(User.birth_date, User.gender).join(Patient, Patient.user_id == User.id)
    )).all()
    doctor_demographics = (await db.execute(
        select(User.birth_date, User.gender).join(Doctor, Doctor.user_id == User.id)
    )).all()
    patient_ages, patient_genders = empty_age_ranges(), empty_gender_counts()
    doctor_ages, doctor_genders = empty_age_ranges(), empty_gender_counts()
    for birth_date, gender in patient_demographics:
        patient_ages[age_range(calculate_age(birth_date, today))] += 1
        patient_genders[gender_bucket(gender)] += 1
    for birth_date, gender in doctor_demographics:
        doctor_ages[age_range(calculate_age(birth_date, today))] += 1
        doctor_genders[gender_bucket(gender)] += 1
    
    # State distribution (from User)
    state_patients = await db.execute(
        select(User.state, func.count(Patient.id))
        .join(Patient, User.id == Patient.user_id)
        .group_by(User.state)
    )
    
    state_doctors = await db.execute(
        select(User.state, func.count(Doctor.id))
        .join(Doctor, User.id == Doctor.user_id)
        .group_by(User.state)
    )
    
    state_clinics = await db.execute(
        select(User.state, func.count(Clinic.id))
        .join(Clinic, User.id == Clinic.user_id)
        .group_by(User.state)
    )
    
    states_dict = {}
    for state, count in state_patients:
        if state:
            states_dict[state] = {"name": state, "patients": count, "doctors": 0, "clinics": 0}
            
    for state, count in state_doctors:
        if state:
            if state not in states_dict:
                states_dict[state] = {"name": state, "patients": 0, "doctors": 0, "clinics": 0}
            states_dict[state]["doctors"] = count
            
    for state, count in state_clinics:
        if state:
            if state not in states_dict:
                states_dict[state] = {"name": state, "patients": 0, "doctors": 0, "clinics": 0}
            states_dict[state]["clinics"] = count
            
    return {
        "patients_count": patients_count or 0,
        "doctors_count": doctors_count or 0,
        "clinics_count": clinics_count or 0,
        "subscribed_doctors": subs_count or 0,
        "patient_age_ranges": patient_ages,
        "patient_genders": patient_genders,
        "doctor_age_ranges": doctor_ages,
        "doctor_genders": doctor_genders,
        "states": list(states_dict.values())
    }

@router.get("/doctors")
async def get_all_doctors(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # Older Flutter clients still request this endpoint for patient browsing.
    # Keep that client path working with the public projection only.
    if current_user.role == RoleEnum.PATIENT:
        from app.api.v1.endpoints.doctors import get_public_doctors
        return await get_public_doctors(db)
    check_admin(current_user)
    # Fetch active clinic subscriptions to ensure accurate mapping for clinic doctors
    clinic_subs_res = await db.execute(
        select(Subscription).where(
            Subscription.clinic_id.isnot(None),
            Subscription.status == SubscriptionStatus.ACTIVE,
        )
    )
    clinic_subs = {s.clinic_id: s for s in clinic_subs_res.scalars().all()}

    query = select(Doctor, User, Subscription).join(User, Doctor.user_id == User.id).outerjoin(
        Subscription, 
        or_(
            (Subscription.doctor_id == Doctor.id) & (Subscription.status == SubscriptionStatus.ACTIVE),
            (Doctor.clinic_id.isnot(None)) & (or_(Doctor.clinic_join_status.is_(None), Doctor.clinic_join_status == 'approved')) & (Subscription.clinic_id == Doctor.clinic_id) & (Subscription.status == SubscriptionStatus.ACTIVE)
        )
    ).order_by(Doctor.id, Subscription.end_date.desc().nullslast())
    result = await db.execute(query)
    
    doctors_list = []
    seen_doctor_ids = set()
    for doc, user, sub in result:
        if doc.id in seen_doctor_ids:
            continue
        seen_doctor_ids.add(doc.id)

        # Si el doctor pertenece a una clínica con suscripción activa, asociarla
        if doc.clinic_id and (doc.clinic_join_status is None or doc.clinic_join_status == 'approved'):
            c_sub = clinic_subs.get(doc.clinic_id)
            if c_sub:
                if not sub or c_sub.plan == SubscriptionPlan.CLINIC_VIP:
                    sub = c_sub

        days_remaining = 0
        if sub and sub.end_date:
            import datetime
            now_dt = datetime.datetime.utcnow()
            end = sub.end_date.replace(tzinfo=None)
            grace = (sub.grace_end_date.replace(tzinfo=None) if sub.grace_end_date else end + datetime.timedelta(days=GRACE_PERIOD_DAYS))
            effective_grace = min(grace, end + datetime.timedelta(days=GRACE_PERIOD_DAYS))
            if now_dt > effective_grace:
                sub = None
                days_remaining = 0
            else:
                days_remaining = (end - now_dt).days if end > now_dt else 0

        # Also check for pending approval subscriptions
        pending_sub = await db.scalar(select(Subscription).where(
            Subscription.doctor_id == doc.id,
            Subscription.status == SubscriptionStatus.PENDING_APPROVAL
        ))

        is_vip = bool(sub and sub.plan in (SubscriptionPlan.SPONSORED, SubscriptionPlan.CLINIC_VIP))

        from app.core.profile_privacy import redact_phone_numbers
        doctors_list.append({
            "id": doc.id,
            "user_id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            # Admins need the registered contact number even when the doctor
            # hides WhatsApp from public profiles.
            "phone": user.phone or "",
            "specialties": doc.specialties or [],
            "state": user.state,
            "address": doc.clinic_info or user.address or 'Sin dirección registrada',
            "bio": redact_phone_numbers(doc.bio, user.show_whatsapp),
            "consultation_fee": doc.consultation_fee or 0.0,
            "avatar_url": user.avatar_url,
            "is_vip": is_vip,
            "plan": sub.plan.value if sub else "Ninguno",
            "subscription_id": sub.id if sub else None,
            "days_remaining": days_remaining,
            "clinic_id": doc.clinic_id,
            "is_blocked": bool(getattr(user, "is_blocked", False)),
            # Pending payment info
            "pending_sub_id": pending_sub.id if pending_sub else None,
            "pending_plan": pending_sub.plan.value if pending_sub else None,
            "pending_reference": pending_sub.reference_number if pending_sub else None,
            "pending_amount_bs": pending_sub.amount_bs if pending_sub else None,
        })
        
    return doctors_list


@router.get("/clinics")
async def get_all_clinics(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    query = select(Clinic, User, Subscription).join(User, Clinic.user_id == User.id).outerjoin(
        Subscription, 
        (Subscription.clinic_id == Clinic.id) & (Subscription.status == SubscriptionStatus.ACTIVE)
    ).order_by(Clinic.id, Subscription.end_date.desc().nullslast())
    result = await db.execute(query)
    
    clinics_list = []
    seen_clinic_ids = set()
    for clinic, user, sub in result:
        if clinic.id in seen_clinic_ids:
            continue
        seen_clinic_ids.add(clinic.id)

        days_remaining = 0
        if sub and sub.end_date:
            import datetime
            now = datetime.datetime.utcnow()
            end = sub.end_date.replace(tzinfo=None)
            days_remaining = (end - now).days if end > now else 0

        pending_sub = await db.scalar(select(Subscription).where(
            Subscription.clinic_id == clinic.id,
            Subscription.status == SubscriptionStatus.PENDING_APPROVAL
        ))

        clinics_list.append({
            "id": clinic.id,
            "user_id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "specialties": ["Clínica"],
            "state": user.state,
            "address": user.address or 'Sin dirección registrada',
            "consultation_fee": 0.0,
            "avatar_url": user.avatar_url,
            "is_vip": sub is not None and sub.plan == SubscriptionPlan.CLINIC_VIP,
            "plan": sub.plan.value if sub else "Ninguno",
            "subscription_id": sub.id if sub else None,
            "days_remaining": days_remaining,
            "is_blocked": bool(getattr(user, "is_blocked", False)),
            "pending_sub_id": pending_sub.id if pending_sub else None,
            "pending_plan": pending_sub.plan.value if pending_sub else None,
            "pending_reference": pending_sub.reference_number if pending_sub else None,
            "pending_amount_bs": pending_sub.amount_bs if pending_sub else None,
        })
        
    return clinics_list


@router.get("/patients")
async def get_all_patients(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    query = select(Patient, User).join(User, Patient.user_id == User.id).order_by(User.first_name, User.last_name)
    result = await db.execute(query)
    
    patients_list = []
    for patient, user in result:
        patients_list.append({
            "id": patient.id,
            "user_id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "phone": user.phone,
            "state": user.state,
            "avatar_url": user.avatar_url,
            "is_blocked": bool(getattr(user, "is_blocked", False)),
        })
        
    return patients_list


@router.patch("/users/{user_id}/toggle-block")
async def toggle_user_block(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_admin(current_user)
    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="No puedes bloquear tu propia cuenta de administrador.")
    
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    
    user.is_blocked = not bool(getattr(user, "is_blocked", False))
    await db.commit()
    await db.refresh(user)
    return {
        "user_id": user.id,
        "is_blocked": user.is_blocked,
        "message": f"Usuario {'bloqueado' if user.is_blocked else 'desbloqueado'} exitosamente."
    }


@router.delete("/patients/{patient_id}")
async def delete_patient_record(
    patient_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_admin(current_user)
    patient = await db.scalar(select(Patient).where(Patient.id == patient_id))
    if not patient:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")
    
    from app.models.appointments import Appointment
    await db.execute(delete(Appointment).where(Appointment.patient_id == patient.id))
    await delete_user_owned_data(db, [patient.user_id])
    await db.delete(patient)
    patient_user = await db.get(User, patient.user_id)
    if patient_user:
        await db.delete(patient_user)
    await db.commit()
    return {"message": "Paciente y sus registros asociados eliminados"}

@router.post("/subscriptions/{doctor_id}/activate")
async def activate_subscription(
    doctor_id: int,
    plan: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    doc = await db.scalar(select(Doctor).where(Doctor.id == doctor_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Doctor not found")
        
    import datetime
    now = datetime.datetime.utcnow()
    
    # Deactivate existing
    existing = await db.execute(select(Subscription).where(Subscription.doctor_id == doctor_id, Subscription.status == SubscriptionStatus.ACTIVE))
    existing_subs = existing.scalars().all()
    
    new_days = 30
    
    if existing_subs:
        old_sub = existing_subs[0]
        for e in existing_subs:
            e.status = SubscriptionStatus.CANCELLED
            
        if old_sub.end_date and old_sub.end_date.replace(tzinfo=None) > now:
            remaining_days = (old_sub.end_date.replace(tzinfo=None) - now).days
            
            if old_sub.plan in [SubscriptionPlan.BASIC, SubscriptionPlan.FEATURED] and plan == 'sponsored':
                new_days = remaining_days // 2
            elif old_sub.plan == SubscriptionPlan.SPONSORED and plan in ['basic', 'featured']:
                new_days = remaining_days * 2
            else:
                new_days = remaining_days
                
            if new_days < 0:
                new_days = 0

    end_date = now + datetime.timedelta(days=new_days)
    new_sub = Subscription(
        doctor_id=doctor_id,
        plan=SubscriptionPlan(plan),
        status=SubscriptionStatus.ACTIVE,
        start_date=now,
        end_date=end_date,
        grace_end_date=end_date + datetime.timedelta(days=GRACE_PERIOD_DAYS)
    )
    db.add(new_sub)
    await sync_doctor_plan_flags(db, doctor_id, new_sub.plan)
    await db.commit()
    return {"message": "Subscription activated"}

@router.post("/subscriptions/{doctor_id}/renew")
async def renew_subscription(
    doctor_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    sub = await db.scalar(select(Subscription).where(Subscription.doctor_id == doctor_id, Subscription.status == SubscriptionStatus.ACTIVE))
    if not sub:
        raise HTTPException(status_code=400, detail="No active subscription to renew")
        
    import datetime
    sub.end_date = sub.end_date + datetime.timedelta(days=30)
    await db.commit()
    return {"message": "Subscription renewed"}

@router.post("/subscriptions/{doctor_id}/deactivate")
async def deactivate_subscription(
    doctor_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    subs = (await db.scalars(select(Subscription).where(
        Subscription.doctor_id == doctor_id,
        Subscription.status.in_([SubscriptionStatus.ACTIVE, SubscriptionStatus.GRACE_PERIOD])
    ))).all()
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    for sub in subs:
        sub.status = SubscriptionStatus.CANCELLED
        sub.end_date = now
        sub.grace_end_date = now

    doc = await db.get(Doctor, doctor_id)
    if doc:
        doc.is_sponsored = False
        doc.is_featured = False
        doc.sponsored_priority = 99

    await db.commit()
    return {"message": "Subscription deactivated"}

@router.post("/clinic_subscriptions/{clinic_id}/activate")
async def activate_clinic_subscription(
    clinic_id: int,
    plan: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    cli = await db.scalar(select(Clinic).where(Clinic.id == clinic_id))
    if not cli:
        raise HTTPException(status_code=404, detail="Clinic not found")
        
    import datetime
    now = datetime.datetime.utcnow()
    
    existing = await db.execute(select(Subscription).where(Subscription.clinic_id == clinic_id, Subscription.status == SubscriptionStatus.ACTIVE))
    existing_subs = existing.scalars().all()
    
    new_days = 30
    
    if existing_subs:
        old_sub = existing_subs[0]
        for e in existing_subs:
            e.status = SubscriptionStatus.CANCELLED
            
        if old_sub.end_date and old_sub.end_date.replace(tzinfo=None) > now:
            new_days = (old_sub.end_date.replace(tzinfo=None) - now).days

    end_date = now + datetime.timedelta(days=new_days)
    new_sub = Subscription(
        clinic_id=clinic_id,
        plan=SubscriptionPlan(plan),
        status=SubscriptionStatus.ACTIVE,
        start_date=now,
        end_date=end_date,
        grace_end_date=end_date + datetime.timedelta(days=GRACE_PERIOD_DAYS)
    )
    db.add(new_sub)
    await db.commit()
    return {"message": "Subscription activated"}

@router.post("/clinic_subscriptions/{clinic_id}/renew")
async def renew_clinic_subscription(
    clinic_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    sub = await db.scalar(select(Subscription).where(Subscription.clinic_id == clinic_id, Subscription.status == SubscriptionStatus.ACTIVE))
    if not sub:
        raise HTTPException(status_code=400, detail="No active subscription to renew")
        
    import datetime
    sub.end_date = sub.end_date + datetime.timedelta(days=30)
    await db.commit()
    return {"message": "Subscription renewed"}

@router.post("/clinic_subscriptions/{clinic_id}/deactivate")
async def deactivate_clinic_subscription(
    clinic_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    sub = await db.scalar(select(Subscription).where(Subscription.clinic_id == clinic_id, Subscription.status == SubscriptionStatus.ACTIVE))
    if sub:
        sub.status = SubscriptionStatus.CANCELLED
        await db.commit()
    return {"message": "Subscription deactivated"}

@router.get("/payment-receipts/{owner_kind}/{owner_id}")
async def list_payment_receipts(
    owner_kind: Literal["doctor", "clinic"],
    owner_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_admin(current_user)
    owner_column = Subscription.doctor_id if owner_kind == "doctor" else Subscription.clinic_id
    receipts = await db.execute(
        select(Subscription.id, Subscription.reference_number, Subscription.amount_bs,
               Subscription.created_at)
        .where(owner_column == owner_id,
               Subscription.screenshot_base64.is_not(None),
               Subscription.screenshot_base64 != "")
        .order_by(Subscription.created_at.desc(), Subscription.id.desc())
    )
    return [
        {"id": sub_id, "reference": reference, "amount_bs": amount, "created_at": created_at}
        for sub_id, reference, amount, created_at in receipts
    ]


@router.get("/payment-receipts/{sub_id}")
async def get_payment_receipt(
    sub_id: int,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_admin(current_user)
    screenshot = await db.scalar(
        select(Subscription.screenshot_base64).where(Subscription.id == sub_id)
    )
    if not screenshot:
        raise HTTPException(status_code=404, detail="Comprobante no disponible.")
    response.headers["Cache-Control"] = "no-store"
    return {"screenshot_base64": screenshot}


@router.get("/doctors/{user_id}/certificate")
async def get_doctor_certificate(
    user_id: int,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_admin(current_user)
    row = (await db.execute(
        select(
            Doctor.medical_license_certificate_base64,
            Doctor.medical_license_certificate_mime_type,
        ).where(Doctor.user_id == user_id)
    )).first()
    if not row or not row[0]:
        raise HTTPException(status_code=404, detail="Certificado no disponible.")
    response.headers["Cache-Control"] = "private, max-age=300"
    return {
        "certificate_base64": row[0],
        "certificate_mime_type": row[1],
    }


@router.post("/subscriptions/{sub_id}/approve")
async def approve_subscription(
    sub_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    sub = await db.scalar(select(Subscription).where(Subscription.id == sub_id))
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
        
    import datetime
    
    # Cancel previous active subscriptions for this doctor (not the one being approved)
    if sub.doctor_id:
        existing = await db.execute(select(Subscription).where(
            Subscription.doctor_id == sub.doctor_id, 
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.id != sub.id
        ))
        for e in existing.scalars():
            e.status = SubscriptionStatus.CANCELLED
    
    if sub.clinic_id:
        existing = await db.execute(select(Subscription).where(
            Subscription.clinic_id == sub.clinic_id, 
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.id != sub.id
        ))
        for e in existing.scalars():
            e.status = SubscriptionStatus.CANCELLED
            
        from app.core.clinic_access import clinic_doctor_limit
        new_limit = clinic_doctor_limit(sub.plan)
        # Fetch active doctors ordered by id (oldest first or newest first? Let's say we keep oldest and expel newest, or just the last in the list)
        doctors_query = select(Doctor).where(
            Doctor.clinic_id == sub.clinic_id,
            Doctor.clinic_join_status == "approved"
        ).order_by(Doctor.id)
        active_doctors = (await db.execute(doctors_query)).scalars().all()
        if len(active_doctors) > new_limit:
            excess = len(active_doctors) - new_limit
            # Expel the last 'excess' doctors
            doctors_to_expel = active_doctors[-excess:]
            for doc in doctors_to_expel:
                doc.clinic_id = None
                doc.clinic_join_status = None
        
    sub.status = SubscriptionStatus.ACTIVE
    sub.start_date = datetime.datetime.utcnow()
    if sub.doctor_id:
        doctor_to_approve = await db.scalar(select(Doctor).where(Doctor.id == sub.doctor_id))
        if doctor_to_approve:
            doctor_to_approve.is_approved = True
        await sync_doctor_plan_flags(db, sub.doctor_id, sub.plan)
    # Set grace end date (3 days after end_date)
    if sub.end_date:
        sub.grace_end_date = sub.end_date + datetime.timedelta(days=GRACE_PERIOD_DAYS)
    
    # Update notification to approved
    notifs = await db.execute(select(Notification).where(Notification.action_url == f"approve_subscription:{sub.id}"))
    for n in notifs.scalars():
        n.is_read = True
        n.title = "Pago Aprobado"
        n.message = f"La suscripción plan {sub.plan.value} fue activada exitosamente."
        
    # Notify the doctor/clinic their plan was approved
    try:
        target_user_id = None
        if sub.doctor_id:
            doc = await db.scalar(select(Doctor).where(Doctor.id == sub.doctor_id))
            if doc:
                target_user_id = doc.user_id
        elif sub.clinic_id:
            from app.models.clinics import Clinic
            clinic = await db.scalar(select(Clinic).where(Clinic.id == sub.clinic_id))
            if clinic:
                clinic.is_approved = True
                target_user_id = clinic.user_id
        
        if target_user_id:
            approval_notif = Notification(
                user_id=target_user_id,
                type=NotificationType.DOCTOR_APPROVED,
                title="¡Suscripción Aprobada!",
                message=f"Tu plan {sub.plan.value} ha sido activado. ¡Bienvenido a Salud Now!",
                action_url=None
            )
            db.add(approval_notif)
            
            # Send Firebase push notification
            from app.core.firebase import send_push_notification
            target_user = await db.scalar(select(User).where(User.id == target_user_id))
            if target_user and target_user.fcm_token:
                send_push_notification(
                    target_user.fcm_token,
                    "¡Suscripción Aprobada!",
                    f"Tu plan {sub.plan.value} ha sido activado. ¡Bienvenido a Salud Now!"
                )
    except Exception as e:
        print(f"Error sending approval notification: {e}")
        
    await db.commit()
    if target_user_id:
        try:
            from app.services.email import send_approval_email
            recipient = await db.get(User, target_user_id)
            if recipient:
                await send_approval_email(
                    recipient.email,
                    f"{recipient.first_name} {recipient.last_name}".strip(),
                    "clínica" if sub.clinic_id else "perfil médico",
                    sub.plan.value,
                )
        except Exception as email_error:
            logger.warning("No se pudo enviar el correo de aprobación: %s", email_error)
    return {"message": "Subscription approved"}


@router.post("/subscriptions/{sub_id}/reject")
async def reject_subscription(
    sub_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    check_admin(current_user)
    
    sub = await db.scalar(select(Subscription).where(Subscription.id == sub_id))
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
        
    sub.status = SubscriptionStatus.CANCELLED
    
    notifs = await db.execute(select(Notification).where(Notification.action_url == f"approve_subscription:{sub.id}"))
    for n in notifs.scalars():
        n.is_read = True
        n.title = "Pago Rechazado"
        n.message = "La solicitud de suscripción fue rechazada."
        
    await db.commit()
    return {"message": "Subscription rejected"}
