# app/api/v1/endpoints/admin.py
from datetime import datetime, timedelta, timezone
import json
import random
import re
from typing import Dict, List, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, status
from pydantic import BaseModel, EmailStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import BadRequestException, NotFoundException, UnauthorizedException
from app.core.redis import get_redis
from app.core.security import create_access_token, decode_token, hash_password, verify_password
from app.models.affiliate import Affiliate, AffiliatePayout, AffiliateReferral
from app.models.order import Order
from app.models.settings import StoreSettings
from app.models.shop import Shop, StoreCustomization
from app.models.user import Collaborator, User
from app.models.wallet import Wallet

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


def _format_fr_datetime(dt: datetime) -> str:
    d = _ensure_utc(dt)
    return f"{d.day} {FR_MONTHS_SHORT[d.month]} · {d.hour:02d}:{d.minute:02d}"


async def _ensure_admin_log_table(db: AsyncSession) -> None:
    await db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS admin_activity_logs (
                id UUID PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                actor VARCHAR(128) NOT NULL,
                action TEXT NOT NULL,
                category VARCHAR(32) NOT NULL DEFAULT 'admin'
            )
            """
        )
    )


async def _resolve_admin_name(db: AsyncSession, current_admin: dict) -> str:
    sub = current_admin.get("sub")
    if sub and sub != "admin-root":
        try:
            uid = uuid.UUID(str(sub))
            u = (await db.execute(select(User.full_name).where(User.id == uid))).scalar_one_or_none()
            if u:
                return u
        except Exception:
            pass
    return "Souleymane S."


async def _record_admin_log(
    db: AsyncSession,
    actor: str,
    action: str,
    category: str = "admin",
) -> None:
    now = datetime.now(timezone.utc)
    log_id = uuid.uuid4()
    try:
        await _ensure_admin_log_table(db)
        await db.execute(
            text(
                """
                INSERT INTO admin_activity_logs (id, created_at, actor, action, category)
                VALUES (:id, :created_at, :actor, :action, :category)
                """
            ),
            {
                "id": str(log_id),
                "created_at": now,
                "actor": actor[:128],
                "action": action,
                "category": category[:32],
            },
        )
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass

    try:
        redis = await get_redis()
        payload = json.dumps(
            {
                "id": str(log_id),
                "created_at": now.isoformat(),
                "actor": actor,
                "action": action,
                "category": category,
            }
        )
        await redis.lpush("admin:activity_logs", payload)
        await redis.ltrim("admin:activity_logs", 0, 299)
    except Exception:
        pass


@router.post("/login", response_model=AdminLoginResponse)
async def admin_login(data: AdminLoginRequest, db: AsyncSession = Depends(get_db)):
    email_clean = data.email.strip().lower()

    stmt = select(User).where(User.email == email_clean, User.is_deleted == False)
    user = (await db.execute(stmt)).scalars().first()

    authenticated_sub = None
    admin_name = "Souleymane S."
    admin_role = "Superadministrateur"

    if user and user.role in ADMIN_ALLOWED_ROLES:
        if not user.is_active:
            raise UnauthorizedException("Ce compte administrateur est suspendu.")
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
    await _record_admin_log(db, admin_name, "s’est connecté à la console d’administration", "auth")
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
    current_admin: dict = Depends(get_current_admin),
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
    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(db, actor, f"a passé {shops[0].name} au plan {data.plan}", "merchants")
    return {"status": "ok", "plan": data.plan}


@router.post("/merchants/{merchant_id}/extend-trial")
async def extend_merchant_trial(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_admin: dict = Depends(get_current_admin),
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

    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(db, actor, f"a prolongé l’essai de {primary_shop.name} de 7 jours", "merchants")
    return {"status": "ok", "trial_until": trial_until.isoformat()}


@router.patch("/merchants/{merchant_id}/suspend")
async def toggle_merchant_suspension(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_admin: dict = Depends(get_current_admin),
):
    user = (
        await db.execute(select(User).where(User.id == merchant_id, User.is_deleted == False))
    ).scalars().first()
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
    shop_label = shops[0].name if shops else user.full_name
    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(
        db,
        actor,
        f"{'a suspendu' if new_status == 'Suspendu' else 'a réactivé'} {shop_label}",
        "merchants",
    )
    return {"status": "ok", "merchant_status": new_status}


@router.delete("/merchants/{merchant_id}", status_code=status.HTTP_200_OK)
async def delete_merchant_account(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_admin: dict = Depends(get_current_admin),
):
    user = (
        await db.execute(select(User).where(User.id == merchant_id, User.is_deleted == False))
    ).scalars().first()
    if not user:
        raise NotFoundException("Compte marchand introuvable.")

    shops = (
        await db.execute(select(Shop).where(Shop.owner_id == merchant_id, Shop.is_deleted == False))
    ).scalars().all()
    shop_label = shops[0].name if shops else user.full_name

    now = datetime.now(timezone.utc)
    user.is_deleted = True
    user.is_active = False
    user.deleted_at = now

    for s in shops:
        s.is_deleted = True
        s.is_active = False
        s.status = "Supprimé"
        s.deleted_at = now

    await db.commit()
    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(db, actor, f"a supprimé définitivement le compte {shop_label}", "merchants")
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
    current_admin: dict = Depends(get_current_admin),
):
    """Attribue l'accès au menu Partenaire pour un marchand donné."""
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
    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(db, actor, f"a attribué l’accès Partenaire à {user.full_name}", "partners")
    return {
        "status": "ok",
        "partner_access": True,
        "affiliate_code": aff.affiliate_code,
    }


@router.post("/partners/{merchant_id}/revoke")
async def revoke_partner_access(
    merchant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_admin: dict = Depends(get_current_admin),
):
    """Révoque l'accès au menu Partenaire pour un marchand donné (grise le menu)."""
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
    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(db, actor, f"a révoqué l’accès Partenaire de {user.full_name}", "partners")
    return {
        "status": "ok",
        "partner_access": False,
    }


# ---------------------------------------------------------------------------
# Gestion globale des Utilisateurs & Superadministrateurs
# ---------------------------------------------------------------------------

class AdminUserCreateRequest(BaseModel):
    full_name: str
    email: EmailStr
    phone_dial: str = "+225"
    phone_number: str
    password: str
    country: str = "Côte d’Ivoire"
    role: str = "Superadministrateur"
    shop_name: Optional[str] = None


class AdminUserRoleUpdateRequest(BaseModel):
    role: str


@router.get("/users")
async def list_admin_users(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    """Liste globale de tous les utilisateurs de la plateforme (Superadmins, Marchands, Collaborateurs)."""
    users = (
        await db.execute(select(User).where(User.is_deleted == False).order_by(User.created_at.desc()))
    ).scalars().all()

    shops = (
        await db.execute(select(Shop).where(Shop.is_deleted == False).order_by(Shop.created_at.asc()))
    ).scalars().all()
    shops_by_owner: Dict[uuid.UUID, List[Shop]] = {}
    shop_name_by_id: Dict[uuid.UUID, str] = {}
    for s in shops:
        shops_by_owner.setdefault(s.owner_id, []).append(s)
        shop_name_by_id[s.id] = s.name

    collabs = (
        await db.execute(select(Collaborator).where(Collaborator.is_deleted == False))
    ).scalars().all()
    collab_shop_by_email: Dict[str, str] = {}
    collab_shop_by_phone: Dict[str, str] = {}
    for c in collabs:
        sname = shop_name_by_id.get(c.shop_id)
        if sname:
            if c.email:
                collab_shop_by_email[c.email.strip().lower()] = sname
            if c.phone:
                collab_shop_by_phone[c.phone.strip()] = sname

    items = []
    superadmins_count = 0
    owners_count = 0
    active_count = 0
    suspended_count = 0

    for u in users:
        owned = shops_by_owner.get(u.id, [])
        primary_shop = owned[0].name if owned else (
            collab_shop_by_email.get(u.email.strip().lower())
            or collab_shop_by_phone.get((u.phone_number or "").strip())
            or "—"
        )
        if u.role in ADMIN_ALLOWED_ROLES:
            superadmins_count += 1
        elif u.role == "Propriétaire":
            owners_count += 1

        if u.is_active:
            active_count += 1
        else:
            suspended_count += 1

        items.append(
            {
                "id": str(u.id),
                "full_name": u.full_name,
                "email": u.email,
                "phone": _format_phone(u.phone_dial, u.phone_number),
                "country": u.country or "Côte d’Ivoire",
                "role": u.role,
                "is_active": bool(u.is_active),
                "is_verified": bool(u.is_verified),
                "shops_count": len(owned),
                "shop_name": primary_shop,
                "since": _format_fr_date(u.created_at),
            }
        )

    return {
        "items": items,
        "summary": {
            "total": len(items),
            "superadmins_count": superadmins_count,
            "owners_count": owners_count,
            "active_count": active_count,
            "suspended_count": suspended_count,
        },
    }


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_admin_user(
    data: AdminUserCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: dict = Depends(get_current_admin),
):
    """Crée un nouvel utilisateur ou un nouveau Superadministrateur sur la plateforme."""
    clean_name = data.full_name.strip()
    clean_email = data.email.strip().lower()
    clean_phone = re.sub(r"\s+", "", data.phone_number.strip())
    clean_dial = data.phone_dial.strip() or "+225"

    if len(clean_name) < 2:
        raise BadRequestException("Veuillez saisir un nom complet valide.")
    if len(data.password) < 6:
        raise BadRequestException("Le mot de passe doit contenir au moins 6 caractères.")
    if not clean_phone:
        raise BadRequestException("Veuillez renseigner un numéro de téléphone.")

    dup_email = (
        await db.execute(select(User).where(User.email == clean_email, User.is_deleted == False))
    ).scalars().first()
    if dup_email:
        raise BadRequestException("Un compte actif utilise déjà cette adresse email.")

    dup_phone = (
        await db.execute(select(User).where(User.phone_number == clean_phone, User.is_deleted == False))
    ).scalars().first()
    if dup_phone:
        raise BadRequestException("Un compte actif utilise déjà ce numéro de téléphone.")

    new_user = User(
        full_name=clean_name,
        email=clean_email,
        phone_dial=clean_dial,
        phone_number=clean_phone,
        password_hash=hash_password(data.password),
        country=data.country.strip() or "Côte d’Ivoire",
        role=data.role.strip() or "Superadministrateur",
        is_verified=True,
        is_active=True,
    )
    db.add(new_user)
    await db.flush()

    created_shop_name = "—"
    if new_user.role == "Propriétaire":
        sname = (data.shop_name or f"Boutique {clean_name.split()[0]}").strip()
        base_slug = re.sub(r"[^a-z0-9]+", "-", sname.lower()).strip("-") or "boutique"
        slug = f"{base_slug[:24]}-{random.randint(100, 999)}"
        shop = Shop(
            owner_id=new_user.id,
            name=sname,
            slug=slug,
            domain=f"{slug}.kolix.shop",
            plan="Kolix Grow",
            orders_count=0,
            max_orders=1500,
            status="En ligne",
            is_active=True,
            accent_color="#6C4CF1",
        )
        db.add(shop)
        await db.flush()
        db.add(StoreCustomization(shop_id=shop.id, template_id="aura_eclat", primary_color="#6C4CF1"))
        db.add(Wallet(shop_id=shop.id))
        db.add(StoreSettings(shop_id=shop.id, slogan=f"Bienvenue chez {sname}"))
        created_shop_name = sname

    await db.commit()
    await db.refresh(new_user)

    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(
        db,
        actor,
        f"a créé le compte {new_user.role} de {new_user.full_name} ({new_user.email})",
        "users",
    )

    return {
        "status": "ok",
        "user": {
            "id": str(new_user.id),
            "full_name": new_user.full_name,
            "email": new_user.email,
            "phone": _format_phone(new_user.phone_dial, new_user.phone_number),
            "country": new_user.country,
            "role": new_user.role,
            "is_active": True,
            "is_verified": True,
            "shops_count": 1 if new_user.role == "Propriétaire" else 0,
            "shop_name": created_shop_name,
            "since": _format_fr_date(new_user.created_at),
        },
    }


@router.patch("/users/{user_id}/role")
async def update_admin_user_role(
    user_id: uuid.UUID,
    data: AdminUserRoleUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: dict = Depends(get_current_admin),
):
    user = (
        await db.execute(select(User).where(User.id == user_id, User.is_deleted == False))
    ).scalars().first()
    if not user:
        raise NotFoundException("Utilisateur introuvable.")

    new_role = data.role.strip()
    if not new_role:
        raise BadRequestException("Rôle invalide.")
    old_role = user.role
    user.role = new_role
    await db.commit()

    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(
        db,
        actor,
        f"a changé le rôle de {user.full_name} ({old_role} → {new_role})",
        "users",
    )
    return {"status": "ok", "role": user.role}


@router.patch("/users/{user_id}/status")
async def toggle_admin_user_status(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_admin: dict = Depends(get_current_admin),
):
    if str(user_id) == str(current_admin.get("sub")):
        raise BadRequestException("Vous ne pouvez pas suspendre votre propre session administrateur.")

    user = (
        await db.execute(select(User).where(User.id == user_id, User.is_deleted == False))
    ).scalars().first()
    if not user:
        raise NotFoundException("Utilisateur introuvable.")

    user.is_active = not bool(user.is_active)
    shops = (
        await db.execute(select(Shop).where(Shop.owner_id == user.id, Shop.is_deleted == False))
    ).scalars().all()
    for s in shops:
        s.status = "En ligne" if user.is_active else "Suspendu"

    await db.commit()
    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(
        db,
        actor,
        f"{'a activé' if user.is_active else 'a suspendu'} l’utilisateur {user.full_name}",
        "users",
    )
    return {"status": "ok", "is_active": bool(user.is_active)}


@router.delete("/users/{user_id}")
async def delete_admin_user(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_admin: dict = Depends(get_current_admin),
):
    if str(user_id) == str(current_admin.get("sub")):
        raise BadRequestException("Vous ne pouvez pas supprimer votre propre compte connecté.")

    user = (
        await db.execute(select(User).where(User.id == user_id, User.is_deleted == False))
    ).scalars().first()
    if not user:
        raise NotFoundException("Utilisateur introuvable.")

    now = datetime.now(timezone.utc)
    user.is_deleted = True
    user.is_active = False
    user.deleted_at = now

    shops = (
        await db.execute(select(Shop).where(Shop.owner_id == user.id, Shop.is_deleted == False))
    ).scalars().all()
    for s in shops:
        s.is_deleted = True
        s.is_active = False
        s.status = "Supprimé"
        s.deleted_at = now

    await db.commit()
    actor = await _resolve_admin_name(db, current_admin)
    await _record_admin_log(db, actor, f"a supprimé l’utilisateur {user.full_name} ({user.email})", "users")
    return {"status": "ok", "deleted": True}


# ---------------------------------------------------------------------------
# Journal d'activité dynamique (Actions Admin + Événements système réels)
# ---------------------------------------------------------------------------

@router.get("/logs")
async def get_admin_activity_logs(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    entries: List[dict] = []

    # 1. Logs persistés des actions administrateur (PostgreSQL)
    db_logs_loaded = False
    try:
        await _ensure_admin_log_table(db)
        rows = (
            await db.execute(
                text(
                    """
                    SELECT id, created_at, actor, action, category
                    FROM admin_activity_logs
                    ORDER BY created_at DESC
                    LIMIT 120
                    """
                )
            )
        ).all()
        for r in rows:
            ts = _ensure_utc(r[1])
            entries.append(
                {
                    "id": str(r[0]),
                    "ts": ts,
                    "when": _format_fr_datetime(ts),
                    "who": r[2],
                    "what": r[3],
                    "category": r[4] or "admin",
                }
            )
        db_logs_loaded = True
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass

    # Fallback Redis si PostgreSQL n'a pas encore de table ou est vide
    if not db_logs_loaded or len(entries) == 0:
        try:
            redis = await get_redis()
            raw_list = await redis.lrange("admin:activity_logs", 0, 119)
            for raw in raw_list or []:
                parsed = json.loads(raw)
                ts = _ensure_utc(datetime.fromisoformat(parsed["created_at"]))
                entries.append(
                    {
                        "id": parsed.get("id", str(uuid.uuid4())),
                        "ts": ts,
                        "when": _format_fr_datetime(ts),
                        "who": parsed.get("actor", "Admin"),
                        "what": parsed.get("action", ""),
                        "category": parsed.get("category", "admin"),
                    }
                )
        except Exception:
            pass

    # 2. Événements réels récents de la plateforme (inscriptions, boutiques, parrainages)
    recent_users = (
        await db.execute(
            select(User).where(User.is_deleted == False).order_by(User.created_at.desc()).limit(35)
        )
    ).scalars().all()
    user_name_map: Dict[uuid.UUID, str] = {u.id: u.full_name for u in recent_users}
    for u in recent_users:
        ts = _ensure_utc(u.created_at)
        entries.append(
            {
                "id": f"usr-{u.id}",
                "ts": ts,
                "when": _format_fr_datetime(ts),
                "who": u.full_name,
                "what": f"s’est inscrit sur Kolix en tant que {u.role}",
                "category": "system",
            }
        )

    recent_shops = (
        await db.execute(
            select(Shop).where(Shop.is_deleted == False).order_by(Shop.created_at.desc()).limit(35)
        )
    ).scalars().all()
    for s in recent_shops:
        ts = _ensure_utc(s.created_at)
        owner_name = user_name_map.get(s.owner_id, "Marchand")
        entries.append(
            {
                "id": f"shp-{s.id}",
                "ts": ts,
                "when": _format_fr_datetime(ts),
                "who": owner_name,
                "what": f"a ouvert la boutique {s.name} ({s.domain})",
                "category": "system",
            }
        )

    recent_refs = (
        await db.execute(select(AffiliateReferral).order_by(AffiliateReferral.created_at.desc()).limit(25))
    ).scalars().all()
    for r in recent_refs:
        ts = _ensure_utc(r.created_at)
        entries.append(
            {
                "id": f"ref-{r.id}",
                "ts": ts,
                "when": _format_fr_datetime(ts),
                "who": "Système",
                "what": f"a enregistré le parrainage de {r.referred_shop_name} ({r.source})",
                "category": "system",
            }
        )

    recent_payouts = (
        await db.execute(select(AffiliatePayout).order_by(AffiliatePayout.created_at.desc()).limit(20))
    ).scalars().all()
    for p in recent_payouts:
        ts = _ensure_utc(p.created_at)
        entries.append(
            {
                "id": f"pay-{p.id}",
                "ts": ts,
                "when": _format_fr_datetime(ts),
                "who": "Système",
                "what": f"a traité {p.payout_type} ({int(p.amount):,} FCFA)".replace(",", " "),
                "category": "system",
            }
        )

    entries.sort(key=lambda e: e["ts"], reverse=True)
    serialized = [{k: v for k, v in e.items() if k != "ts"} for e in entries[:150]]
    return {
        "items": serialized,
        "total": len(serialized),
    }
