# app/api/v1/endpoints/affiliates.py
from typing import Annotated
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.core.dependencies import get_current_shop, get_current_user
from app.core.exceptions import BadRequestException, NotFoundException
from app.models.affiliate import Affiliate, AffiliatePayout, AffiliateReferral
from app.models.shop import Shop
from app.models.user import User
from app.models.wallet import Wallet, WalletTransaction
from app.schemas.affiliate import (
    AffiliateReferralResponse,
    AffiliateSummaryResponse,
    TransferCommissionRequest,
    SubscribeWithCommissionRequest,
)
from app.schemas.common import StandardResponse

router = APIRouter(prefix="/affiliates", tags=["Affiliation & Partenaires"])

ADMIN_GRANTED_REASON = "Accès accordé par l'administrateur"
DEFAULT_LOCKED_REASON = "Programme sur invitation / Accès restreint"


def _has_partner_access(aff: Affiliate | None) -> bool:
    return bool(aff and (not aff.is_locked) and (aff.lock_reason == ADMIN_GRANTED_REASON))


@router.get("/summary", response_model=StandardResponse[AffiliateSummaryResponse])
async def get_affiliate_summary(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)]
):
    """Synthèse des gains d'affiliation, lien de parrainage et code promo."""
    stmt = select(Affiliate).where(Affiliate.user_id == current_user.id)
    res = await db.execute(stmt)
    aff = res.scalars().first()

    if not aff:
        import random
        import re
        base_slug = re.sub(r"[^a-z0-9]", "", (current_user.full_name or "kolix").lower())[:12] or "kolix"
        aff = Affiliate(
            user_id=current_user.id,
            affiliate_code=f"KX{(current_user.full_name or 'KX')[:3].upper()}{random.randint(10, 99)}",
            affiliate_slug=f"{base_slug}{random.randint(10, 99)}",
            available_balance=0.0,
            total_earned=0.0,
            is_locked=True,
            lock_reason=DEFAULT_LOCKED_REASON,
        )
        db.add(aff)
        await db.commit()
        await db.refresh(aff)
    elif not _has_partner_access(aff) and not aff.is_locked:
        aff.is_locked = True
        aff.lock_reason = aff.lock_reason or DEFAULT_LOCKED_REASON
        await db.commit()
        await db.refresh(aff)

    # Referrals
    stmt_ref = select(AffiliateReferral).where(AffiliateReferral.affiliate_id == aff.id)
    r_res = await db.execute(stmt_ref)
    referrals = r_res.scalars().all()

    # Génération dynamique des gains sur les 6 derniers mois glissants
    from datetime import datetime
    month_names = ["Jan.", "Fév.", "Mars", "Avr.", "Mai", "Juin", "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc."]
    now = datetime.now()
    
    monthly_gains = []
    for i in range(5, -1, -1):
        m_idx = (now.month - 1 - i) % 12
        y_offset = (now.month - 1 - i) // 12
        target_year = now.year + y_offset
        m_label = month_names[m_idx]
        
        m_amount = 0.0
        for r in referrals:
            if r.status in ["Actif", "En cours", "Clôturé"]:
                r_date = r.created_at if hasattr(r, "created_at") and r.created_at else now
                diff_m = (target_year - r_date.year) * 12 + ((m_idx + 1) - r_date.month)
                if 0 <= diff_m < max(r.months_count, 1):
                    m_amount += float(r.monthly_commission or 0.0)

        # Si l'affilié a un solde gagné réel et que le mois courant n'a pas encore cumulé
        if i == 0 and m_amount == 0 and float(aff.total_earned) > 0:
            m_amount = float(aff.available_balance) or float(aff.total_earned)

        monthly_gains.append({
            "month": m_label,
            "amount": int(round(m_amount))
        })

    return StandardResponse(
        data=AffiliateSummaryResponse(
            affiliate_code=aff.affiliate_code,
            affiliate_slug=aff.affiliate_slug,
            affiliate_link=f"kolix.app/r/{aff.affiliate_slug}",
            available_balance=float(aff.available_balance),
            total_earned=float(aff.total_earned),
            is_locked=not _has_partner_access(aff),
            lock_reason=aff.lock_reason or DEFAULT_LOCKED_REASON,
            monthly_gains=monthly_gains,
            referrals=[AffiliateReferralResponse.model_validate(r) for r in referrals]
        )
    )

@router.post("/transfer", response_model=StandardResponse[dict])
async def transfer_commissions(
    data: TransferCommissionRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    shop: Annotated[Shop, Depends(get_current_shop)],
    db: Annotated[AsyncSession, Depends(get_db)]
):
    """Transférer instantanément ses gains d'affiliation vers son portefeuille marchand."""
    stmt = select(Affiliate).where(Affiliate.user_id == current_user.id)
    res = await db.execute(stmt)
    aff = res.scalar_one_or_none()
    if not aff or aff.available_balance < data.amount:
        raise BadRequestException("Solde de commissions insuffisant pour ce transfert.")

    if not _has_partner_access(aff):
        raise BadRequestException(f"L'espace partenaire est verrouillé ({aff.lock_reason or DEFAULT_LOCKED_REASON}). Transfert impossible.")

    aff.available_balance -= data.amount

    # Credit shop wallet
    stmt_w = select(Wallet).where(Wallet.shop_id == shop.id)
    w_res = await db.execute(stmt_w)
    wallet = w_res.scalar_one_or_none()
    if wallet:
        wallet.digital_balance += data.amount
        tx = WalletTransaction(
            wallet_id=wallet.id,
            ref=f"AFF-{int(data.amount)}",
            who="Transfert Programme Partenaire",
            mode="Wave",
            status="Validé",
            amount=data.amount,
            is_credit=True,
            is_cash=False
        )
        db.add(tx)

    payout = AffiliatePayout(
        affiliate_id=aff.id,
        amount=data.amount,
        payout_type="Transfert Portefeuille",
        status="Validé"
    )
    db.add(payout)
    await db.commit()

    return StandardResponse(message=f"{int(data.amount):,} FCFA transférés vers votre portefeuille Kolix !".replace(",", " "))

@router.post("/subscribe-with-commissions", response_model=StandardResponse[dict])
async def subscribe_with_commissions(
    data: SubscribeWithCommissionRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    shop: Annotated[Shop, Depends(get_current_shop)],
    db: Annotated[AsyncSession, Depends(get_db)]
):
    """Activer ou prolonger un abonnement Kolix en utilisant les commissions d'affiliation collectées."""
    stmt = select(Affiliate).where(Affiliate.user_id == current_user.id)
    res = await db.execute(stmt)
    aff = res.scalar_one_or_none()
    if not aff:
        raise NotFoundException("Profil partenaire non trouvé.")
    if not _has_partner_access(aff):
        raise BadRequestException(f"L'espace partenaire est verrouillé ({aff.lock_reason or DEFAULT_LOCKED_REASON}).")

    PLAN_PRICES = {
        "Start": 5000,
        "Grow": 10000,
        "Pro": 15000,
        "Empire": 50000
    }
    clean_plan = data.plan_name.replace("Kolix ", "").strip()
    unit_cost = PLAN_PRICES.get(clean_plan, 10000)
    duration = max(1, data.duration_months)
    total_cost = unit_cost * duration

    if float(aff.available_balance) < total_cost:
        raise BadRequestException(
            f"Solde de commissions insuffisant ({int(aff.available_balance):,} FCFA). "
            f"L'abonnement Kolix {clean_plan} pour {duration} mois requiert {total_cost:,} FCFA."
        )

    # Déduction du solde disponible
    aff.available_balance = float(aff.available_balance) - total_cost

    full_plan_name = f"Kolix {clean_plan}"
    if shop:
        shop.plan = full_plan_name

    payout = AffiliatePayout(
        affiliate_id=aff.id,
        amount=total_cost,
        payout_type=f"Activation Abonnement · {full_plan_name} ({duration} mois)",
        status="Validé"
    )
    db.add(payout)
    await db.commit()
    await db.refresh(aff)

    return StandardResponse(
        message=f"Félicitations ! Votre abonnement {full_plan_name} ({duration} mois) a été activé avec succès grâce à vos gains partenaires !",
        data={
            "plan": full_plan_name,
            "duration_months": duration,
            "amount_debited": total_cost,
            "remaining_balance": float(aff.available_balance)
        }
    )


