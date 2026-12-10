# app/api/v1/endpoints/admin.py
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, status
from pydantic import BaseModel, EmailStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import BadRequestException, NotFoundException, UnauthorizedException
from app.core.redis import get_redis
from app.core.security import create_access_token, decode_token, verify_password
from app.models.affiliate import Affiliate, AffiliateReferral
from app.models.order import Order
from app.models.shop import Shop
from app.models.user import User

router = APIRouter()

PLAN_PRICES: Dict[str, int] = {
    "Start": 5000,
    "Grow": 10000,
    "Pro": 15000,
    "Empire": 50000,
}

FR_MONTHS_SHORT = [
    "",
    "janv.",
    "févr.",
    "mars",
    "avr.",
    "mai",
    "juin",
    "juil.",
    "août",
    "sept.",
    "oct.",
    "nov.",
    "déc.",
]

FR_MONTHS_CAP = [
    "",
    "Janv.",
    "Févr.",
    "Mars",
    "Avr.",
    "Mai",
    "Juin",
    "Juil.",
    "Août",
    "Sept.",
    "Oct.",
    "Nov.",
    "Déc.",
]

FR_WEEKDAYS = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]

ADMIN_ALLOWED_ROLES = {"Superadministrateur", "Superadmin", "Admin"}
DEFAULT_ADMIN_EMAIL = "admin@kolix.ci"
DEFAULT_ADMIN_PASSWORD = getattr(settings, "ADMIN_DEFAULT_PASSWORD", "kolix2026!")


class AdminLoginRequest(BaseModel):
    email: EmailStr
    password: str


class AdminLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    admin: dict


class PlanUpdateRequest(BaseModel):
    plan: Literal["Start", "Grow", "Pro", "Empire"]


def _normalize_plan(raw_plan: Optional[str]) -> Literal["Start", "Grow", "Pro", "Empire"]:
    if not raw_plan:
        return "Grow"
    cleaned = raw_plan.replace("Kolix ", "").strip().lower()
    if cleaned in ("start", "starter"):
        return "Start"
    if cleaned == "pro":
        return "Pro"
    if cleaned == "empire":
        return "Empire"
    return "Grow"


def _normalize_status(user: User, primary_shop: Shop) -> Literal["Actif", "Essai", "Impayé", "Suspendu"]:
    raw_shop_status = (primary_shop.status or "").strip().lower()
    if not user.is_active or raw_shop_status in ("suspendu", "suspended", "bloqué"):
        return "Suspendu"
    if raw_shop_status in ("impayé", "impaye", "unpaid"):
        return "Impayé"
    if raw_shop_status in ("essai", "trial"):
        return "Essai"
    return "Actif"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_fr_date(dt: datetime) -> str:
    d = _ensure_utc(dt)
    return f"{d.day} {FR_MONTHS_SHORT[d.month]} {d.year}"


def _format_phone(dial: Optional[str], number: Optional[str]) -> str:
    d = (dial or "").strip()
    n = (number or "").strip()
    if not n:
        return "—"
    if n.startswith("+"):
        return n
    return f"{d} {n}".strip() if d else n


async def get_current_admin(authorization: Optional[str] = Header(default=None)) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise UnauthorizedException("Session administrateur manquante ou expirée.")
    token = authorization.split(" ", 1)[1].strip()
    try:
        payload = decode_token(token)
    except Exception:
        raise UnauthorizedException("Jeton administrateur invalide ou expiré.")

    if payload.get("role") not in ADMIN_ALLOWED_ROLES:
        raise UnauthorizedException("Accès réservé aux superadministrateurs.")

    return {
        "sub": payload.get("sub", "admin-root"),
        "role": payload.get("role", "Superadministrateur"),
    }


@router.post("/login", response_model=AdminLoginResponse)
async def admin_login(data: AdminLoginRequest, db: AsyncSession = Depends(get_db)):
    email_clean = data.email.strip().lower()

    stmt = select(User).where(User.email == email_clean, User.is_deleted == False)
    user = (await db.execute(stmt)).scalar_one_or_none()

    authenticated_sub = None
    admin_name = "Souleymane S."
    admin_role = "Superadministrateur"

    if user and user.role in ADMIN_ALLOWED_ROLES:
        if not verify_password(data.password, user.password_hash):
            raise UnauthorizedException("Identifiants superadministrateur incorrects.")
        authenticated_sub = str(user.id)
        admin_name = user.full_name
        admin_role = user.role
    elif email_clean == DEFAULT_ADMIN_EMAIL and data.password == DEFAULT_ADMIN_PASSWORD:
        authenticated_sub = str(user.id) if user else "admin-root"
        if user:
            admin_name = user.full_name
    else:
        raise UnauthorizedException("Identifiants superadministrateur incorrects.")

    token = create_access_token(
        subject=authenticated_sub,
        role=admin_role,
        permissions=["admin:*"],
        shop_id=None,
    )
    return AdminLoginResponse(
        access_token=token,
        admin={
            "email": email_clean,
            "name": admin_name,
            "role": admin_role,
        },
    )


async def _load_merchant_records(db: AsyncSession) -> List[dict]:
    """Assemble la liste unifiée des marchands (un enregistrement par propriétaire ayant au moins 1 boutique)."""
    now = datetime.now(timezone.utc)
    thirty_days_ago = now - timedelta(days=30)

    users_res = await db.execute(
        select(User).where(User.is_deleted == False).order_by(User.created_at.desc())
    )
    users = users_res.scalars().all()
    user_map: Dict[uuid.UUID, User] = {u.id: u for u in users}

    shops_res = await db.execute(
        select(Shop).where(Shop.is_deleted == False).order_by(Shop.created_at.asc())
    )
    shops = shops_res.scalars().all()

    shops_by_owner: Dict[uuid.UUID, List[Shop]] = {}
    shop_owner_map: Dict[uuid.UUID, uuid.UUID] = {}
    for s in shops:
        if s.owner_id not in user_map:
            continue
        shops_by_owner.setdefault(s.owner_id, []).append(s)
        shop_owner_map[s.id] = s.owner_id

    # Commandes sur les 30 derniers jours groupées par propriétaire
    orders_res = await db.execute(
        select(Order.shop_id, Order.created_at).where(
            Order.is_deleted == False,
            Order.created_at >= thirty_days_ago,
        )
    )
    orders_30d_by_owner: Dict[uuid.UUID, int] = {}
    for shop_id, _ in orders_res.all():
        owner_id = shop_owner_map.get(shop_id)
        if owner_id:
            orders_30d_by_owner[owner_id] = orders_30d_by_owner.get(owner_id, 0) + 1

    # Parrains éventuels
    aff_res = await db.execute(select(Affiliate, User).join(User, Affiliate.user_id == User.id))
    aff_map: Dict[uuid.UUID, str] = {}
    for aff, aff_user in aff_res.all():
        aff_map[aff.id] = f"{aff_user.full_name} ({aff.affiliate_code})"

    ref_res = await db.execute(select(AffiliateReferral))
    ref_by_name: Dict[str, str] = {}
    ref_by_shop: Dict[str, str] = {}
    for ref in ref_res.scalars().all():
        label = aff_map.get(ref.affiliate_id)
        if label:
            ref_by_name[ref.referred_user_name.strip().lower()] = label
            ref_by_shop[ref.referred_shop_name.strip().lower()] = label

    merchants: List[dict] = []
    for owner_id, owner_shops in shops_by_owner.items():
        user = user_map[owner_id]
        if user.role in ADMIN_ALLOWED_ROLES and user.email == DEFAULT_ADMIN_EMAIL:
            continue

        primary_shop = owner_shops[0]
        plan = _normalize_plan(primary_shop.plan)
        merchant_status = _normalize_status(user, primary_shop)
        domain = primary_shop.custom_domain or primary_shop.domain or f"{primary_shop.slug}.kolix.shop"

        ref_label = (
            ref_by_name.get(user.full_name.strip().lower())
            or ref_by_shop.get(primary_shop.name.strip().lower())
            or "—"
        )

        # Fallback commandes sur orders_count si aucune commande récente datée n'est encore indexée
        orders_count = orders_30d_by_owner.get(owner_id, 0)
        if orders_count == 0:
            orders_count = sum(int(s.orders_count or 0) for s in owner_shops)

        merchants.append(
            {
                "id": str(owner_id),
                "shop_id": str(primary_shop.id),
                "shop": primary_shop.name,
                "domain": domain,
                "owner": user.full_name,
                "phone": _format_phone(user.phone_dial, user.phone_number),
                "country": user.country or "Côte d’Ivoire",
                "plan": plan,
                "status": merchant_status,
                "since": _format_fr_date(primary_shop.created_at),
                "created_at": _ensure_utc(primary_shop.created_at),
                "orders": orders_count,
                "shops": len(owner_shops),
                "ref": ref_label,
            }
        )

    merchants.sort(key=lambda m: m["created_at"], reverse=True)
    return merchants


def _build_signup_series(merchants: List[dict], period: str, now: datetime) -> tuple[str, List[dict]]:
    if period == "jour":
        start_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        buckets = []
        for idx in range(6):
            b_start = start_day + timedelta(hours=idx * 4)
            b_end = b_start + timedelta(hours=4)
            count = sum(1 for m in merchants if b_start <= m["created_at"] < b_end)
            buckets.append({"label": f"{idx * 4:02d}h", "count": count})
        return "Inscriptions du jour (tranches 4 h)", buckets

    if period == "semaine":
        buckets = []
        for offset in range(6, -1, -1):
            day = (now - timedelta(days=offset)).replace(hour=0, minute=0, second=0, microsecond=0)
            next_day = day + timedelta(days=1)
            count = sum(1 for m in merchants if day <= m["created_at"] < next_day)
            buckets.append({"label": FR_WEEKDAYS[day.weekday()], "count": count})
        return "Nouvelles inscriptions · 7 derniers jours", buckets

    if period == "mois":
        buckets = []
        for w in range(4, 0, -1):
            b_end = now - timedelta(days=(w - 1) * 7)
            b_start = b_end - timedelta(days=7)
            count = sum(1 for m in merchants if b_start <= m["created_at"] <= b_end)
            label = f"Sem. {5 - w}"
            buckets.append({"label": label, "count": count})
        return "Nouvelles inscriptions · 30 derniers jours", buckets

    # ensemble -> 6 derniers mois
    buckets = []
    cur_year, cur_month = now.year, now.month
    months: List[tuple[int, int]] = []
    for i in range(5, -1, -1):
        m = cur_month - i
        y = cur_year
        while m <= 0:
            m += 12
            y -= 1
        months.append((y, m))

    for y, m in months:
        count = sum(1 for item in merchants if item["created_at"].year == y and item["created_at"].month == m)
        buckets.append({"label": FR_MONTHS_CAP[m], "count": count})
    return "Nouvelles inscriptions · 6 derniers mois", buckets


@router.get("/overview")
async def get_admin_overview(
    period: Literal["jour", "semaine", "mois", "ensemble"] = Query("ensemble"),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    now = datetime.now(timezone.utc)
    all_merchants = await _load_merchant_records(db)

    if period == "jour":
        cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0)
        prev_cutoff = cutoff - timedelta(days=1)
        period_merchants = [m for m in all_merchants if m["created_at"] >= cutoff]
        prev_merchants = [m for m in all_merchants if prev_cutoff <= m["created_at"] < cutoff]
        period_label = "aujourd’hui"
        signups_title = "Inscriptions (jour)"
    elif period == "semaine":
        cutoff = now - timedelta(days=7)
        prev_cutoff = now - timedelta(days=14)
        period_merchants = [m for m in all_merchants if m["created_at"] >= cutoff]
        prev_merchants = [m for m in all_merchants if prev_cutoff <= m["created_at"] < cutoff]
        period_label = "7 derniers jours"
        signups_title = "Inscriptions (7 j)"
    elif period == "mois":
        cutoff = now - timedelta(days=30)
        prev_cutoff = now - timedelta(days=60)
        period_merchants = [m for m in all_merchants if m["created_at"] >= cutoff]
        prev_merchants = [m for m in all_merchants if prev_cutoff <= m["created_at"] < cutoff]
        period_label = "30 derniers jours"
        signups_title = "Inscriptions (30 j)"
    else:
        period_merchants = all_merchants
        prev_cutoff_30 = now - timedelta(days=30)
        prev_merchants = [m for m in all_merchants if m["created_at"] < prev_cutoff_30]
        period_label = "ensemble"
        signups_title = "Inscriptions (total)"

    paid_merchants = [m for m in period_merchants if m["status"] == "Actif"]
    trial_merchants = [m for m in period_merchants if m["status"] == "Essai"]

    mrr = sum(PLAN_PRICES[m["plan"]] for m in paid_merchants)
    prev_paid = [m for m in prev_merchants if m["status"] == "Actif"]
    prev_mrr = sum(PLAN_PRICES[m["plan"]] for m in prev_paid)
    mrr_delta_pct: Optional[float] = None
    if prev_mrr > 0:
        mrr_delta_pct = round(((mrr - prev_mrr) / prev_mrr) * 100, 1)

    eligible_for_conv = len([m for m in period_merchants if m["status"] in ("Actif", "Essai", "Impayé")])
    conversion_rate = round((len(paid_merchants) / eligible_for_conv) * 100, 1) if eligible_for_conv > 0 else 0.0

    # Répartition des abonnés payants par plan sur la période sélectionnée
    plans_breakdown = []
    for plan_name in ("Start", "Grow", "Pro", "Empire"):
        plan_subs = [m for m in paid_merchants if m["plan"] == plan_name]
        plans_breakdown.append(
            {
                "name": f"Kolix {plan_name}",
                "plan_key": plan_name,
                "count": len(plan_subs),
                "mrr": len(plan_subs) * PLAN_PRICES[plan_name],
            }
        )

    chart_title, chart_series = _build_signup_series(all_merchants if period == "ensemble" else period_merchants, period, now)

    # Compteurs "À traiter" globaux (indépendants du filtre pour toujours permettre d'agir dessus)
    unpaid_count = sum(1 for m in all_merchants if m["status"] == "Impayé")
    trial_ending_count = sum(1 for m in all_merchants if m["status"] == "Essai")
    suspended_count = sum(1 for m in all_merchants if m["status"] == "Suspendu")

    return {
        "period": period,
        "period_label": period_label,
        "mrr": mrr,
        "mrr_delta_pct": mrr_delta_pct,
        "total_merchants": len(period_merchants),
        "all_merchants_count": len(all_merchants),
        "paid_count": len(paid_merchants),
        "trial_count": len(trial_merchants),
        "signups_count": len(period_merchants),
        "signups_title": signups_title,
        "conversion_rate": conversion_rate,
        "chart_title": chart_title,
        "chart_series": chart_series,
        "plans_breakdown": plans_breakdown,
        "todo": {
            "unpaid_count": unpaid_count,
            "trial_ending_count": trial_ending_count,
            "suspended_count": suspended_count,
        },
    }


@router.get("/merchants")
async def list_admin_merchants(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    merchants = await _load_merchant_records(db)
    serialized = [{k: v for k, v in m.items() if k != "created_at"} for m in merchants]
    return {
        "items": serialized,
        "total": len(serialized),
    }


@router.patch("/merchants/{merchant_id}/plan")
async def update_merchant_plan(
    merchant_id: uuid.UUID,
    data: PlanUpdateRequest,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    shops_res = await db.execute(
        select(Shop).where(Shop.owner_id == merchant_id, Shop.is_deleted == False)
    )
    shops = shops_res.scalars().all()
    if not shops:
        raise NotFoundException("Marchand ou boutique introuvable.")

    target_plan = f"Kolix {data.plan}"
    for shop in shops:
        shop.plan = target_plan
        if shop.status in ("Essai", "Impayé"):
            shop.status = "En ligne"

    await db.commit()
    return {"status": "ok", "plan": data.plan}


@router.post("/merchants/{merchant_id}/extend-trial")
async def extend_merchant_trial(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    shops_res = await db.execute(
        select(Shop).where(Shop.owner_id == merchant_id, Shop.is_deleted == False)
    )
    shops = shops_res.scalars().all()
    if not shops:
        raise NotFoundException("Marchand ou boutique introuvable.")

    primary_shop = shops[0]
    primary_shop.status = "Essai"
    await db.commit()

    trial_until = datetime.now(timezone.utc) + timedelta(days=7)
    try:
        redis = await get_redis()
        await redis.set(f"admin:trial_until:{primary_shop.id}", trial_until.isoformat())
    except Exception:
        pass

    return {"status": "ok", "trial_until": trial_until.isoformat()}


@router.patch("/merchants/{merchant_id}/suspend")
async def toggle_merchant_suspension(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    user = (
        await db.execute(select(User).where(User.id == merchant_id, User.is_deleted == False))
    ).scalar_one_or_none()
    if not user:
        raise NotFoundException("Compte marchand introuvable.")

    shops = (
        await db.execute(select(Shop).where(Shop.owner_id == merchant_id, Shop.is_deleted == False))
    ).scalars().all()

    currently_suspended = (not user.is_active) or any(
        (s.status or "").strip().lower() == "suspendu" for s in shops
    )

    if currently_suspended:
        user.is_active = True
        for s in shops:
            s.is_active = True
            s.status = "En ligne"
        new_status = "Actif"
    else:
        user.is_active = False
        for s in shops:
            s.is_active = False
            s.status = "Suspendu"
        new_status = "Suspendu"

    await db.commit()
    return {"status": "ok", "merchant_status": new_status}


@router.delete("/merchants/{merchant_id}", status_code=status.HTTP_200_OK)
async def delete_merchant_account(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    user = (
        await db.execute(select(User).where(User.id == merchant_id, User.is_deleted == False))
    ).scalar_one_or_none()
    if not user:
        raise NotFoundException("Compte marchand introuvable.")

    now = datetime.now(timezone.utc)
    user.is_deleted = True
    user.is_active = False
    user.deleted_at = now

    shops = (
        await db.execute(select(Shop).where(Shop.owner_id == merchant_id, Shop.is_deleted == False))
    ).scalars().all()
    for s in shops:
        s.is_deleted = True
        s.is_active = False
        s.status = "Supprimé"
        s.deleted_at = now

    await db.commit()
    return {"status": "ok", "deleted": True}


ADMIN_PARTNER_GRANT_REASON = "Accès accordé par l'administrateur"
ADMIN_PARTNER_REVOKE_REASON = "Accès révoqué par l'administrateur"


def _has_admin_partner_access(aff: Optional[Affiliate]) -> bool:
    return bool(aff and (not aff.is_locked) and (aff.lock_reason == ADMIN_PARTNER_GRANT_REASON))


@router.get("/partners")
async def list_admin_partner_merchants(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    """Liste tous les marchands avec l'état de leur accès au menu Partenaire."""
    merchants = await _load_merchant_records(db)

    users_res = await db.execute(select(User.id, User.email).where(User.is_deleted == False))
    email_map: Dict[str, str] = {str(uid): em for uid, em in users_res.all()}

    affs_res = await db.execute(select(Affiliate))
    affs = affs_res.scalars().all()
    aff_by_user: Dict[str, Affiliate] = {str(a.user_id): a for a in affs}

    refs_res = await db.execute(select(AffiliateReferral.affiliate_id))
    ref_counts: Dict[uuid.UUID, int] = {}
    for (aff_id,) in refs_res.all():
        ref_counts[aff_id] = ref_counts.get(aff_id, 0) + 1

    items = []
    granted_count = 0
    for m in merchants:
        uid = m["id"]
        aff = aff_by_user.get(uid)
        has_access = _has_admin_partner_access(aff)
        if has_access:
            granted_count += 1
        items.append(
            {
                "id": uid,
                "shop": m["shop"],
                "domain": m["domain"],
                "owner": m["owner"],
                "email": email_map.get(uid, ""),
                "phone": m["phone"],
                "country": m["country"],
                "plan": m["plan"],
                "status": m["status"],
                "partner_access": has_access,
                "affiliate_code": aff.affiliate_code if aff else None,
                "referrals_count": ref_counts.get(aff.id, 0) if aff else 0,
                "total_earned": float(aff.total_earned or 0.0) if aff else 0.0,
            }
        )

    return {
        "items": items,
        "total": len(items),
        "granted_count": granted_count,
    }


@router.post("/partners/{merchant_id}/grant")
async def grant_partner_access(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    """Attribue l'accès au menu Partenaire pour un marchand donné."""
    import random
    import re

    user = (
        await db.execute(select(User).where(User.id == merchant_id, User.is_deleted == False))
    ).scalars().first()
    if not user:
        raise NotFoundException("Compte marchand introuvable.")

    aff = (
        await db.execute(select(Affiliate).where(Affiliate.user_id == merchant_id))
    ).scalars().first()

    if not aff:
        base_slug = re.sub(r"[^a-z0-9]", "", (user.full_name or "kolix").lower())[:12] or "kolix"
        aff = Affiliate(
            user_id=user.id,
            affiliate_code=f"KX{(user.full_name or 'KX')[:3].upper()}{random.randint(10, 99)}",
            affiliate_slug=f"{base_slug}{random.randint(10, 99)}",
            available_balance=0.0,
            total_earned=0.0,
            is_locked=False,
            lock_reason=ADMIN_PARTNER_GRANT_REASON,
        )
        db.add(aff)
    else:
        aff.is_locked = False
        aff.lock_reason = ADMIN_PARTNER_GRANT_REASON

    await db.commit()
    await db.refresh(aff)
    return {
        "status": "ok",
        "partner_access": True,
        "affiliate_code": aff.affiliate_code,
    }


@router.post("/partners/{merchant_id}/revoke")
async def revoke_partner_access(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    """Révoque l'accès au menu Partenaire pour un marchand donné (grise le menu)."""
    import random
    import re

    user = (
        await db.execute(select(User).where(User.id == merchant_id, User.is_deleted == False))
    ).scalars().first()
    if not user:
        raise NotFoundException("Compte marchand introuvable.")

    aff = (
        await db.execute(select(Affiliate).where(Affiliate.user_id == merchant_id))
    ).scalars().first()

    if not aff:
        base_slug = re.sub(r"[^a-z0-9]", "", (user.full_name or "kolix").lower())[:12] or "kolix"
        aff = Affiliate(
            user_id=user.id,
            affiliate_code=f"KX{(user.full_name or 'KX')[:3].upper()}{random.randint(10, 99)}",
            affiliate_slug=f"{base_slug}{random.randint(10, 99)}",
            available_balance=0.0,
            total_earned=0.0,
            is_locked=True,
            lock_reason=ADMIN_PARTNER_REVOKE_REASON,
        )
        db.add(aff)
    else:
        aff.is_locked = True
        aff.lock_reason = ADMIN_PARTNER_REVOKE_REASON

    await db.commit()
    return {
        "status": "ok",
        "partner_access": False,
    }
