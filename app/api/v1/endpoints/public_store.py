# app/api/v1/endpoints/public_store.py
from datetime import datetime, timezone
import uuid
from typing import Annotated, Optional
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.core.database import get_db
from app.core.exceptions import NotFoundException
from app.models.product import Product
from app.models.settings import StoreSettings
from app.models.shop import Shop, StoreCustomization
from app.schemas.common import StandardResponse
from app.schemas.order import OrderResponse, PublicCheckoutRequest
from app.schemas.product import ProductResponse
from app.services.order_service import OrderService

router = APIRouter(prefix="/public", tags=["Vitrine & Checkout COD Public"])

@router.get("/store/{slug}", response_model=StandardResponse[dict])
async def get_public_store(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)]
):
    """Récupère les informations publiques d'une boutique vitrine par son ID, slug ou domaine."""
    clean_slug = slug.strip()
    cond = (
        (Shop.slug == clean_slug) |
        (Shop.domain == clean_slug) |
        (Shop.custom_domain == clean_slug)
    )
    try:
        shop_uuid = uuid.UUID(clean_slug)
        cond = cond | (Shop.id == shop_uuid)
    except Exception:
        pass

    stmt = (
        select(Shop)
        .options(
            selectinload(Shop.customization),
            selectinload(Shop.settings),
            selectinload(Shop.products)
        )
        .where(cond, Shop.is_deleted == False)
    )
    res = await db.execute(stmt)
    shop = res.scalar_one_or_none()
    if not shop:
        raise NotFoundException("Boutique", slug)

    active_products = [p for p in shop.products if p.status == "Actif" and not p.is_deleted]
    offer_cfg = shop.customization.offer_config if (shop.customization and isinstance(shop.customization.offer_config, dict)) else {}
    cms = offer_cfg.get("storefront_cms", {}) if isinstance(offer_cfg, dict) else {}

    return StandardResponse(
        data={
            "id": str(shop.id),
            "name": shop.name,
            "slug": shop.slug,
            "domain": shop.domain,
            "accent_color": shop.accent_color,
            "status": shop.status,
            "customization": {
                "template_id": shop.customization.template_id if shop.customization else "aura_eclat",
                "primary_color": shop.customization.primary_color if shop.customization else (shop.accent_color or "#6C4CF1"),
                "logo_url": shop.customization.logo_url if shop.customization else None,
                "banner_url": shop.customization.banner_url if shop.customization else None,
                "sections": shop.customization.sections if shop.customization else [],
                "is_single_product_store": shop.customization.is_single_product_store if shop.customization else True,
                "stock_urgency_count": shop.customization.stock_urgency_count if shop.customization else 14,
                "countdown_enabled": shop.customization.countdown_enabled if shop.customization else True,
                "offer_config": offer_cfg,
                "shop_name": cms.get("shop_name") or shop.name,
                "slogan": cms.get("slogan") or (shop.settings.slogan if shop.settings else None),
                "whatsapp_phone": cms.get("whatsapp_phone"),
                "banner_enabled": cms.get("banner_enabled", True),
                "products_enabled": cms.get("products_enabled", True),
                "reassurance_enabled": cms.get("reassurance_enabled", True),
            },
            "settings": {
                "slogan": shop.settings.slogan if shop.settings else None,
                "currency": shop.settings.currency if shop.settings else "FCFA (XOF)",
                "pixel_meta_id": shop.settings.pixel_meta_id if shop.settings else None,
                "cod_form_config": shop.settings.cod_form_config if shop.settings else {}
            },
            "products": [ProductResponse.model_validate(p) for p in active_products]
        }
    )

@router.get("/product/{slug}", response_model=StandardResponse[ProductResponse])
async def get_public_product(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)]
):
    """Fiche produit publique exacte par ID ou slug (sans bascule sur un autre produit)."""
    clean_slug = slug.strip()
    cond = (Product.slug == clean_slug) | (Product.name.ilike(clean_slug))
    try:
        val_uuid = uuid.UUID(clean_slug)
        cond = cond | (Product.id == val_uuid)
    except Exception:
        pass

    stmt = (
        select(Product)
        .options(selectinload(Product.shop).selectinload(Shop.customization))
        .where(cond, Product.is_deleted == False)
    )
    res = await db.execute(stmt)
    prod = res.scalars().first()
    if not prod:
        raise NotFoundException("Produit", slug)

    resp = ProductResponse.model_validate(prod)
    if prod.shop:
        resp.shop_name = prod.shop.name
        resp.shop_domain = prod.shop.domain
        if prod.shop.customization:
            resp.shop_logo = prod.shop.customization.logo_url
            offer_cfg = prod.shop.customization.offer_config or {}
            cms = offer_cfg.get("storefront_cms", {}) if isinstance(offer_cfg, dict) else {}
            if cms.get("shop_name"):
                resp.shop_name = cms["shop_name"]
    return StandardResponse(data=resp)

@router.post("/orders/checkout", response_model=StandardResponse[dict], status_code=status.HTTP_201_CREATED)
async def checkout_cod_order(
    data: PublicCheckoutRequest,
    db: Annotated[AsyncSession, Depends(get_db)]
):
    """Enregistrement d'une commande COD par l'acheteur final sur la boutique en ligne."""
    order = await OrderService.create_public_cod_order(db, data)
    
    # Notification WebSocket en temps réel à la boutique
    try:
        from app.core.ws_manager import ws_manager
        await ws_manager.broadcast_to_shop(
            order.shop_id,
            "ORDER_CREATED",
            {
                "id": order.id,
                "client_name": order.client_name,
                "total_amount": float(order.total_amount),
                "status": order.status
            }
        )
        await ws_manager.broadcast_to_shop(order.shop_id, "DASHBOARD_UPDATE", {})
    except Exception:
        pass

    return StandardResponse(
        message="Votre commande a bien été enregistrée ! Paiement prévu à la livraison.",
        data={
            "id": order.id,
            "order_id": order.id,
            "shop_id": str(order.shop_id),
            "client_name": order.client_name,
            "client_phone": order.client_phone,
            "total_amount": float(order.total_amount),
            "payment_mode": order.payment_mode,
            "city": order.city,
            "delivery_place": order.delivery_place,
            "status": order.status,
            "product_name": data.product_name or (order.items[0].product_name if order.items else "Produit"),
            "qr_payload": order.qr_payload,
            "created_at": order.created_at.isoformat() if order.created_at else None
        }
    )


class PublicTrackEventRequest(BaseModel):
    shop_id: Optional[str] = None
    product_id: Optional[str] = None
    event: str  # "store_visit" | "product_view" | "form_open"


@router.post("/track", response_model=StandardResponse[dict])
async def track_public_analytics_event(
    data: PublicTrackEventRequest,
    db: Annotated[AsyncSession, Depends(get_db)]
):
    """Enregistre un événement réel de visite boutique, vue fiche produit ou ouverture de formulaire COD."""
    event_key_map = {
        "store_visit": "store_visits",
        "product_view": "product_views",
        "form_open": "forms_opened",
    }
    field_name = event_key_map.get((data.event or "").strip())
    if not field_name:
        return StandardResponse(data={"recorded": False})

    target_shop_id: Optional[uuid.UUID] = None

    if data.shop_id:
        ref = data.shop_id.strip()
        cond = (Shop.slug == ref) | (Shop.domain == ref) | (Shop.custom_domain == ref)
        try:
            cond = cond | (Shop.id == uuid.UUID(ref))
        except Exception:
            pass
        res = await db.execute(select(Shop.id).where(cond, Shop.is_deleted == False))
        target_shop_id = res.scalar_one_or_none()

    if not target_shop_id and data.product_id:
        p_ref = data.product_id.strip()
        p_cond = (Product.slug == p_ref) | (Product.name.ilike(p_ref))
        try:
            p_cond = p_cond | (Product.id == uuid.UUID(p_ref))
        except Exception:
            pass
        p_res = await db.execute(select(Product.shop_id).where(p_cond, Product.is_deleted == False))
        target_shop_id = p_res.scalars().first()

    if not target_shop_id:
        return StandardResponse(data={"recorded": False})

    cust_res = await db.execute(select(StoreCustomization).where(StoreCustomization.shop_id == target_shop_id))
    custom = cust_res.scalar_one_or_none()
    if not custom:
        custom = StoreCustomization(shop_id=target_shop_id)
        db.add(custom)
        await db.flush()

    today_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    offer_cfg = dict(custom.offer_config) if isinstance(custom.offer_config, dict) else {}
    daily = dict(offer_cfg.get("analytics_daily") or {})

    day_entry = dict(daily.get(today_key) or {})
    day_entry[field_name] = int(day_entry.get(field_name, 0)) + 1
    daily[today_key] = day_entry

    # Conserver au maximum les 400 derniers jours pour garder un JSON léger
    if len(daily) > 400:
        sorted_keys = sorted(daily.keys(), reverse=True)[:400]
        daily = {k: daily[k] for k in sorted_keys}

    offer_cfg["analytics_daily"] = daily
    custom.offer_config = offer_cfg

    await db.commit()
    return StandardResponse(data={"recorded": True, "event": data.event, "date": today_key})

