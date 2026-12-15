"""Read-side business rules: which offers are shown, how they are ranked,
freshness labels, price history and deal quality, and search."""
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from rapidfuzz import fuzz
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from .config import settings, stale_hours_for
from .db import is_postgres
from .models import (Category, Offer, PriceHistory, Product, Retailer, SponsoredCampaign, Variant,
                     now)
from .filters import filter_label, filter_source, value_sort_key
from .text import compact, norm, synonyms, tokens

VARIANT_KEYS = {"storage", "ram", "colour", "size", "region"}


def age_hours(ts: datetime) -> float:
    return (now() - ts).total_seconds() / 3600


def freshness(offer: Offer, category_slug=None) -> str:
    """fresh | stale | hidden"""
    h = age_hours(offer.checked_at)
    if h > settings.HIDE_HOURS:
        return "hidden"
    return "stale" if h > stale_hours_for(category_slug) else "fresh"


def humanize_age(ts: datetime) -> str:
    h = age_hours(ts)
    if h < 1:
        return f"{max(1, int(h * 60))} min ago"
    if h < 48:
        return f"{int(h)} h ago"
    return f"{int(h // 24)} days ago"


SAMPLE_DATA_NOTICE = (
    "Sample data: prices, price history, discounts and store details shown for stores marked as sample "
    "are simulated for demonstration. They are not real prices from those stores, and those stores "
    "have not partnered with or been verified by this site.")


def sample_data_active(db: Session) -> bool:
    """True while any active store's listings come from the demo seeder (simulated data)."""
    return db.scalar(select(Retailer.id).where(Retailer.is_sample.is_(True), Retailer.status == "active")
                     .limit(1)) is not None


def visible_offer_filter():
    return and_(Offer.active.is_(True), Offer.match_status == "matched", Offer.variant_id.is_not(None),
                Offer.checked_at >= now() - timedelta(hours=settings.HIDE_HOURS),
                Retailer.status == "active")


def offers_for_variant(db: Session, variant: Variant, sort: str = "delivered", hide_out_of_stock=False):
    q = (select(Offer).join(Retailer).where(Offer.variant_id == variant.id, visible_offer_filter())
         .options(selectinload(Offer.retailer)))
    offers = list(db.scalars(q))
    if hide_out_of_stock:
        offers = [o for o in offers if o.stock_status != "out_of_stock"]
    return rank_offers(offers, sort)


def rank_offers(offers, sort="delivered"):
    """Organic ranking only: price-based, never commission- or sponsor-based.
    In-stock offers come first. 'delivered' puts offers with a known delivered
    price first (lowest first), then offers with unknown shipping by item price."""
    def stock_rank(o):
        return 1 if o.stock_status == "out_of_stock" else 0
    if sort == "item":
        key = lambda o: (stock_rank(o), o.price)
    elif sort == "newest":
        key = lambda o: (stock_rank(o), -o.checked_at.timestamp())
    else:
        key = lambda o: (stock_rank(o), o.delivered_price is None,
                         o.delivered_price if o.delivered_price is not None else o.price)
    return sorted(offers, key=key)


def sponsored_for(db: Session, variant: Variant | None = None, category_id: int | None = None):
    t = now()
    q = (select(SponsoredCampaign).join(Retailer)
         .where(SponsoredCampaign.active.is_(True), SponsoredCampaign.starts_at <= t,
                SponsoredCampaign.ends_at >= t, Retailer.status == "active")
         .options(selectinload(SponsoredCampaign.offer), selectinload(SponsoredCampaign.retailer)))
    res = []
    for c in db.scalars(q):
        if variant and c.offer and c.offer.variant_id == variant.id and c.offer.active:
            res.append(c)
        elif category_id and c.category_id == category_id:
            res.append(c)
    return res


@dataclass
class DailyPoint:
    day: str
    price: Decimal


def price_history(db: Session, variant: Variant, days: int = 90) -> list[DailyPoint]:
    """Lowest observed item price per day across all retailers for a variant.
    Each recorded price is carried forward until it changes."""
    since = now() - timedelta(days=days)
    rows = db.execute(
        select(PriceHistory.offer_id, PriceHistory.price, PriceHistory.captured_at, PriceHistory.stock_status)
        .join(Offer, Offer.id == PriceHistory.offer_id)
        .where(Offer.variant_id == variant.id, Offer.match_status == "matched")
        .order_by(PriceHistory.captured_at)).all()
    if not rows:
        return []
    per_offer = defaultdict(list)
    for oid, price, ts, stock in rows:
        per_offer[oid].append((ts, price, stock))
    start = max(min(r[2] for r in rows), since).date()
    end = now().date()
    out, d = [], start
    while d <= end:
        best = None
        for pts in per_offer.values():
            cur = None
            for ts, price, stock in pts:
                if ts.date() <= d:
                    cur = (price, stock)
                else:
                    break
            if cur and cur[1] != "out_of_stock":
                best = cur[0] if best is None else min(best, cur[0])
        if best is not None:
            out.append(DailyPoint(d.isoformat(), best))
        d += timedelta(days=1)
    return out


def deal_quality(current: Decimal | None, history: list[DailyPoint]) -> dict | None:
    """Compares the current lowest price with the observed 30-day history,
    instead of trusting crossed-out 'was' prices."""
    if current is None or len(history) < 7:
        return None
    recent = [float(p.price) for p in history[-30:]]
    median = statistics.median(recent)
    low = min(recent)
    high = max(recent)
    cur = float(current)
    drop_pct = round((median - cur) / median * 100, 1) if median > 0 else 0.0
    if cur <= low:
        label, tone, score = "Lowest price seen in 30 days", "good", 95
    elif cur < median * 0.97:
        label, tone, score = "Below the usual price", "good", 85
    elif cur > median * 1.03:
        label, tone, score = "Above the usual price", "bad", 35
    else:
        label, tone, score = "Usual price", "neutral", 65
    return {
        "label": label,
        "tone": tone,
        "score": score,
        "drop_pct": drop_pct,
        "median": Decimal(str(round(median))),
        "low": Decimal(str(low)),
        "high": Decimal(str(high)),
    }


def offer_deal_audit(offer: Offer, deal: dict | None) -> dict:
    """Evaluates a retailer's claimed discount ('original_price') against our
    observed 30-day median price to expose artificial 'Fake Markdowns'."""
    claimed_pct = offer.claimed_discount_pct
    if not deal:
        return {
            "badge": f"Claimed {claimed_pct}% OFF" if claimed_pct else None,
            "tone": "neutral",
            "fake_markdown": False,
            "real_drop_pct": None,
        }
    median = float(deal["median"])
    cur = float(offer.price)
    real_drop = round((median - cur) / median * 100, 1) if median > 0 else 0.0
    # Fake markdown: store claims >= 10% off an original_price that is > 8% above the 30-day median,
    # while current price is actually at or above the 30-day median.
    if (offer.original_price and float(offer.original_price) > median * 1.08
            and cur >= median * 0.99 and (claimed_pct or 0) >= 10):
        return {
            "badge": f"Inflated 'Was' Price (30d typical Rs {int(median):,})",
            "tone": "warn",
            "fake_markdown": True,
            "real_drop_pct": real_drop,
        }
    if real_drop >= 5:
        return {
            "badge": f"Verified {int(round(real_drop))}% below 30d median",
            "tone": "good",
            "fake_markdown": False,
            "real_drop_pct": real_drop,
        }
    return {
        "badge": f"{claimed_pct}% off RRP" if claimed_pct else None,
        "tone": "neutral",
        "fake_markdown": False,
        "real_drop_pct": real_drop,
    }


def top_price_drops(db: Session, limit: int = 24) -> list[dict]:
    """Returns products currently priced below their 30-day observed median,
    ranked by verified percentage drop — powering the Live Deal Radar."""
    cards, _, _ = search_products(db, "", in_stock=True, limit=300)
    deals = []
    for c in cards:
        if not c.lowest or not c.product.variants:
            continue
        # pick variant with lowest in-stock price
        best_v = c.product.variants[0]
        for v in c.product.variants:
            v_offers = [o for o in c.offers if o.variant_id == v.id and o.stock_status != "out_of_stock"]
            if v_offers and min(o.price for o in v_offers) == c.lowest:
                best_v = v
                break
        hist = price_history(db, best_v, days=45)
        dq = deal_quality(c.lowest, hist)
        if dq and (dq["drop_pct"] >= 2.0 or dq["tone"] == "good"):
            savings = dq["median"] - c.lowest
            deals.append({
                "card": c,
                "variant": best_v,
                "deal": dq,
                "savings": savings if savings > 0 else Decimal("0"),
                "drop_pct": max(dq["drop_pct"], 0.0),
            })
    deals.sort(key=lambda d: (-d["drop_pct"], -float(d["savings"])))
    return deals[:limit]


def rate_board(db: Session, card: "ProductCard", max_rates: int = 6) -> dict | None:
    """One search result as a rate board: for the product's main variant (the one most stores
    sell, so 128GB and 256GB are never mixed), each store's best new-condition price, its
    claimed sale ("was" price and %), and our audit of that claim against 30-day history.
    Cheapest in-stock store first."""
    offers = [o for o in card.offers if o.variant_id is not None]
    if not offers:
        return None
    by_variant = defaultdict(list)
    for o in offers:
        by_variant[o.variant_id].append(o)
    vid = max(by_variant, key=lambda k: (len({o.retailer_id for o in by_variant[k]}),
                                         -min(float(o.price) for o in by_variant[k])))
    variant = next((v for v in card.product.variants if v.id == vid), None)
    v_offers = [o for o in by_variant[vid] if o.condition == "new"] or by_variant[vid]
    best_per_store = {}
    for o in v_offers:
        cur = best_per_store.get(o.retailer_id)
        key = (o.stock_status == "out_of_stock", o.price)
        if cur is None or key < (cur.stock_status == "out_of_stock", cur.price):
            best_per_store[o.retailer_id] = o
    ranked = sorted(best_per_store.values(), key=lambda o: (o.stock_status == "out_of_stock", o.price))
    in_stock = [o for o in ranked if o.stock_status != "out_of_stock"]
    low = min((o.price for o in in_stock), default=None)
    deal = deal_quality(low, price_history(db, variant, days=45)) if variant else None
    rates = []
    for o in ranked[:max_rates]:
        audit = offer_deal_audit(o, deal)
        rates.append({
            "offer": o, "store": o.retailer, "price": o.price, "was": o.original_price,
            "claimed_pct": o.claimed_discount_pct, "fake": audit["fake_markdown"],
            "real_drop_pct": audit["real_drop_pct"], "promo": o.promo_code,
            "out": o.stock_status == "out_of_stock",
            "best": o.stock_status != "out_of_stock" and o.price == low,
        })
    high = max((o.price for o in in_stock), default=None)
    on_sale = sum(1 for r in rates if r["claimed_pct"] and not r["fake"])
    return {"variant": variant, "rates": rates, "more": max(0, len(ranked) - max_rates), "deal": deal,
            "low": low, "spread": (high - low) if (high is not None and low is not None) else None,
            "on_sale": on_sale, "fakes": sum(1 for r in rates if r["fake"])}


# ---------------------------------------------------------------- search

@dataclass
class ProductCard:
    product: Product
    lowest: Decimal | None
    lowest_delivered: Decimal | None
    stores: int
    updated: datetime | None
    in_stock: bool
    key_spec: str
    offers: list = field(default_factory=list)


def card_for(product: Product, offers: list[Offer]) -> ProductCard:
    live = [o for o in offers if o.stock_status != "out_of_stock"] or offers
    live = [o for o in live if o.condition == "new"] or live  # headline price = new, if sold new
    lowest = min((o.price for o in live), default=None)
    deliv = [o.delivered_price for o in live if o.delivered_price is not None]
    storages = sorted({v.storage for v in product.variants if v.storage}, key=lambda x: value_sort_key("storage", x))
    sizes = sorted({v.size for v in product.variants if v.size}, key=lambda x: value_sort_key("size", x))
    if sizes:
        key_spec = f"Sizes {sizes[0]} to {sizes[-1]}" if len(sizes) > 2 else "Sizes " + ", ".join(sizes)
    else:
        key_spec = ", ".join(storages[:3]) or (product.model_number or "")
    return ProductCard(product, lowest, min(deliv) if deliv else None,
                       len({o.retailer_id for o in offers}),
                       max((o.checked_at for o in offers), default=None),
                       any(o.stock_status != "out_of_stock" for o in offers), key_spec, offers)


def _offers_by_product(db: Session, product_ids):
    if not product_ids:
        return {}
    q = (select(Offer, Variant.product_id).join(Retailer).join(Variant, Variant.id == Offer.variant_id)
         .where(Variant.product_id.in_(product_ids), visible_offer_filter()))
    res = defaultdict(list)
    for o, pid in db.execute(q):
        res[pid].append(o)
    return res


def _token_clause(tok: str):
    alts = synonyms(tok) | ({compact(tok)} if any(c.isdigit() for c in tok) else set())
    return or_(*[Product.search_text.like(f"%{a}%") for a in alts if a])


def search_products(db: Session, q: str = "", *, category: Category | None = None, brand: str | None = None,
                    retailer_id: int | None = None, min_price=None, max_price=None, in_stock=False,
                    spec_filters: dict | None = None, sort="relevance", limit=48, offset=0):
    toks = tokens(q)
    base = select(Product).options(selectinload(Product.variants), selectinload(Product.category))
    if category:
        base = base.where(Product.category_id == category.id)
    if brand:
        base = base.where(func.lower(Product.brand) == brand.lower())
    fuzzy_used = False
    if toks:
        products = list(db.scalars(base.where(and_(*[_token_clause(t) for t in toks])).limit(2000)))
        if not products:  # typo tolerance
            fuzzy_used = True
            qn = norm(q)
            if is_postgres():
                products = list(db.scalars(
                    base.where(func.word_similarity(qn, Product.search_text) > 0.35)
                    .order_by(func.word_similarity(qn, Product.search_text).desc()).limit(200)))
            else:
                pool = list(db.scalars(base.limit(5000)))
                products = [p for p in pool if fuzz.partial_ratio(qn, p.search_text) >= 80]
    else:
        products = list(db.scalars(base.limit(5000)))

    offers = _offers_by_product(db, [p.id for p in products])
    cards = []
    for p in products:
        os_ = offers.get(p.id, [])
        if retailer_id:
            os_ = [o for o in os_ if o.retailer_id == retailer_id]
        os_ = apply_filters(p, os_, spec_filters or {})
        if not os_:
            continue
        c = card_for(p, os_)
        if in_stock and not c.in_stock:
            continue
        if min_price is not None and (c.lowest is None or c.lowest < min_price):
            continue
        if max_price is not None and (c.lowest is None or c.lowest > max_price):
            continue
        cards.append(c)

    cards = sort_cards(cards, q, sort)
    return cards[offset:offset + limit], len(cards), fuzzy_used


def sort_cards(cards, q, sort):
    toks = tokens(q)
    if sort == "price_asc":
        cards.sort(key=lambda c: (c.lowest is None, c.lowest or 0))
    elif sort == "price_desc":
        cards.sort(key=lambda c: -(c.lowest or 0))
    elif sort == "delivered":
        cards.sort(key=lambda c: (c.lowest_delivered is None, c.lowest_delivered or c.lowest or 0))
    elif sort == "newest":
        cards.sort(key=lambda c: c.updated or now(), reverse=True)
    elif toks:
        qn = norm(q)
        cards.sort(key=lambda c: (-fuzz.token_set_ratio(qn, norm(f"{c.product.brand} {c.product.title}")),
                                  -c.stores))
    else:
        cards.sort(key=lambda c: (-c.stores, c.product.title))
    return cards


def _variant_val(v, key):
    return getattr(v, key, None) if key in VARIANT_KEYS else None


def apply_filters(product: Product, offers: list[Offer], filters: dict) -> list[Offer]:
    """filters: {key: [values]}. Values within a key are OR; keys are AND."""
    for key, values in filters.items():
        wanted = {compact(x) for x in (values if isinstance(values, (list, tuple, set)) else [values]) if x}
        if not wanted:
            continue
        src = filter_source(key)
        if src == "spec":
            if compact((product.specs or {}).get(key, "")) not in wanted:
                return []
        elif src == "variant":
            ok = {v.id for v in product.variants if compact(_variant_val(v, key) or "") in wanted}
            offers = [o for o in offers if o.variant_id in ok]
        elif src == "offer":
            offers = [o for o in offers if compact(getattr(o, key, "")) in wanted]
        if not offers:
            return []
    return offers


DEFAULT_KEYS = ["storage", "ram", "size", "colour", "condition"]


def facets(cards: list[ProductCard], keys: list[str] | None = None):
    """Returns brands plus [(key, label, [(value, count)])] for the filter keys,
    showing only values that exist in the current results."""
    keys = keys or DEFAULT_KEYS
    brands = sorted({c.product.brand for c in cards}, key=str.lower)
    out = []
    for key in keys:
        src = filter_source(key)
        counts: dict[str, int] = {}
        display: dict[str, str] = {}
        for c in cards:
            vals = set()
            if src == "spec":
                v = (c.product.specs or {}).get(key)
                if v:
                    vals.add(str(v))
            elif src == "variant":
                vals = {str(_variant_val(v, key)) for v in c.product.variants if _variant_val(v, key)}
            elif src == "offer":
                vals = {str(getattr(o, key)) for o in c.offers}
            for v in vals:
                k = compact(v)
                display.setdefault(k, v)
                counts[k] = counts.get(k, 0) + 1
        if counts:
            vals = sorted(((display[k], n) for k, n in counts.items()), key=lambda x: value_sort_key(key, x[0]))
            out.append((key, filter_label(key), vals))
    return {"brands": brands, "groups": out}


def bank_card_deals(db: Session, card_slug: str = "hbl", category_slug: str = "", limit: int = 24) -> list[dict]:
    """Finds products with the highest total stacked savings (Bank Card + Promo Voucher)
    for a shopper's chosen Pakistani bank card or mobile wallet."""
    from .pakistan_market import net_price_with_card
    cat = db.scalar(select(Category).where(Category.slug == category_slug)) if category_slug else None
    cards, _, _ = search_products(db, "", category=cat, in_stock=True, limit=250)
    results = []
    for c in cards:
        best_net = None
        best_offer = None
        best_calc = None
        for o in c.offers:
            if o.stock_status == "out_of_stock" or o.condition != "new":
                continue
            calc = net_price_with_card(o, card_slug)
            if calc["card_applied"] and (best_net is None or calc["net_item_price"] < best_net):
                best_net = calc["net_item_price"]
                best_offer = o
                best_calc = calc
        if best_offer and best_calc and best_calc["total_discount"] > 0:
            results.append({
                "card": c,
                "offer": best_offer,
                "calc": best_calc,
                "net_price": best_net,
                "saved": best_calc["total_discount"],
            })
    results.sort(key=lambda x: (-float(x["saved"]), float(x["net_price"])))
    return results[:limit]


def smart_budget_advisor(
    db: Session,
    budget_pkr: Decimal | None = None,
    category_slug: str = "",
    priority: str = "value",
    card_slug: str = "",
    limit: int = 6,
) -> list[dict]:
    """Scores and recommends the best products matching a shopper's PKR budget,
    category, use-case priority, and optional Pakistani bank card."""
    from .pakistan_market import ai_buy_verdict, calculate_installments, net_price_with_card
    cat = db.scalar(select(Category).where(Category.slug == category_slug)) if category_slug else None
    cards, _, _ = search_products(db, "", category=cat, in_stock=True, limit=300)
    picks = []
    prio = (priority or "value").lower()

    for c in cards:
        new_offers = [o for o in c.offers if o.stock_status != "out_of_stock" and o.condition == "new"]
        if not new_offers:
            new_offers = [o for o in c.offers if o.stock_status != "out_of_stock"]
        if not new_offers:
            continue

        # Best effective offer considering selected bank card
        best_o = None
        best_calc = None
        for o in new_offers:
            calc = net_price_with_card(o, card_slug)
            if best_o is None or calc["net_item_price"] < best_calc["net_item_price"]:
                best_o, best_calc = o, calc

        eff_price = best_calc["net_item_price"]
        if budget_pkr is not None and eff_price > budget_pkr:
            continue

        # Variant & deal truth
        best_v = next((v for v in c.product.variants if v.id == best_o.variant_id), c.product.variants[0])
        hist = price_history(db, best_v, days=45)
        dq = deal_quality(c.lowest, hist)
        verdict = ai_buy_verdict(c.lowest, dq, c.stores)

        score = float(dq["score"] if dq else 70)
        reasons = []
        if dq and dq["drop_pct"] >= 2.0:
            score += min(dq["drop_pct"] * 1.5, 15)
            reasons.append(f"Trading {dq['drop_pct']}% below its 30-day typical price")
        if best_calc["total_discount"] > 0:
            score += 8
            reasons.append(f"Save extra Rs {int(best_calc['total_discount']):,} with promo/bank discount")
        if getattr(best_o.retailer, "open_parcel", False):
            score += 4
            reasons.append(f"Open-Parcel delivery available at {best_o.retailer.name}")

        specs_blob = " ".join(f"{k}:{v}" for k, v in (c.product.specs or {}).items()).lower()
        title_blob = f"{c.product.title} {best_v.label}".lower()
        if prio == "gaming":
            if any(x in specs_blob or x in title_blob for x in ("120hz", "144hz", "rtx", "snapdragon", "dimensity", "m2", "16gb", "anc")):
                score += 14
                reasons.append("High-refresh / performance hardware suited for gaming & heavy multitasking")
        elif prio == "camera":
            if any(x in specs_blob or x in title_blob for x in ("50 mp", "108 mp", "200 mp", "48 mp", "iphone", "pixel", "galaxy s")):
                score += 14
                reasons.append("Strong camera sensor & image processing in this budget tier")
        elif prio == "battery":
            if any(x in specs_blob or x in title_blob for x in ("5000 mah", "20000 mah", "dc inverter", "m2")):
                score += 12
                reasons.append("All-day battery / high energy efficiency")
        elif prio == "work":
            if any(x in specs_blob or x in title_blob for x in ("core i5", "core i7", "ryzen", "m2", "thinkpad", "pta approved", "anc")):
                score += 12
                reasons.append("Reliable productivity & remote-work configuration")

        if budget_pkr and budget_pkr > 0:
            # Prefer utilizing 55%-98% of budget so we don't suggest a Rs 900 item for a Rs 150,000 phone budget
            utilization = float(eff_price) / float(budget_pkr)
            if 0.50 <= utilization <= 1.0:
                score += 10

        if not reasons:
            reasons.append(f"Verified across {c.stores} stores with strong shopper trust")

        installments = calculate_installments(eff_price, c.product.category.slug if c.product.category else None)
        picks.append({
            "card": c,
            "variant": best_v,
            "offer": best_o,
            "calc": best_calc,
            "effective_price": eff_price,
            "deal": dq,
            "verdict": verdict,
            "score": min(99, int(round(score))),
            "reasons": reasons[:3],
            "lowest_monthly": installments[0]["monthly"] if installments else None,
        })

    picks.sort(key=lambda x: (-x["score"], float(x["effective_price"])))
    return picks[:limit]
