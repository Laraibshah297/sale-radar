"""Real prices from stores' public websites.

Many Pakistani fashion and electronics stores run on Shopify, which publishes every
product, variant, price and "compare at" (was) price at https://<store>/products.json.
For the stores below that list answered when checked, so Sale Radar can read real prices
from it without a data agreement.

These stores are not partners and have not verified anything: pages say the prices are
read from the store's public website. Reading is polite: robots.txt is checked first,
requests identify the bot (see jobs.UA) and pause between pages, and runs happen every
few hours, not continuously. A store that asks to be removed should be set to
status "suspended" in the admin panel.
"""
from __future__ import annotations

import urllib.robotparser

import httpx
from sqlalchemy import delete, func, select

from .models import (MatchCandidate, Offer, PriceHistory, Product, Retailer, Variant)
from .prospects import PROSPECTS
from .text import slugify

# Store domain -> the category used when a product's own type and tags don't say.
STORE_DEFAULT_CATEGORY = {
    "outfitters.com.pk": "Men's Clothing",
    "breakout.com.pk": "Men's Clothing",
    "generation.com.pk": "Women's Clothing",
    "limelight.pk": "Women's Clothing",
    "gulahmedshop.com": "Unstitched Fabric",
    "alkaramstudio.com": "Unstitched Fabric",
    "nishatlinen.com": "Unstitched Fabric",
    "bonanzasatrangi.com": "Women's Clothing",
    "zellbury.com": "Women's Clothing",
    "audionic.co": "Earbuds & Headphones",
}

# (category, words). Checked in order; the first category with a word in the product's
# type, tags or title wins. "women" is checked before "men" because it contains it.
_RULES = [
    ("Shoes", ["shoe", "sandal", "sneaker", "heel", "slipper", "chappal", "khussa", "kolhapuri",
               "loafer", "boot", "flats", "peshawari", "pumps", "mules", "slides", "moccasin"]),
    ("Unstitched Fabric", ["unstitched", "un-stitched", "un stitched"]),
    ("Earbuds & Headphones", ["earbud", "airbud", "headphone", "earphone", "neckband", "speaker", "tws"]),
    ("Power Banks & Chargers", ["power bank", "powerbank", "charger", "charging cable"]),
    ("Smartwatches", ["smartwatch", "smart watch"]),
    ("Beauty & Personal Care", ["perfume", "fragrance", "body mist", "lipstick", "skincare", "lotion"]),
    ("Women's Clothing", ["women", "woman", "ladies", "girls", "kurti", "dupatta", "abaya"]),
    ("Men's Clothing", ["men", "man's", "boys", "gents", "shalwar kameez"]),
]
_NOT_COMPARED = ["bag", "wallet", "belt", "jewel", "earring", "bedsheet", "cushion", "towel",
                 "gift card", "candle", "mug", "sock", "cap"]


def category_for(retailer: Retailer, product: dict) -> str:
    """Map a Shopify product to one of Sale Radar's categories ("" when it is none of them)."""
    tags = product.get("tags") or []
    if isinstance(tags, str):
        tags = tags.split(",")
    text = " ".join([str(product.get("product_type") or ""), " ".join(map(str, tags)),
                     str(product.get("title") or "")]).lower()
    for cat, words in _RULES:
        if any(w in text for w in words):
            return cat
    if any(w in text for w in _NOT_COMPARED):
        return ""
    return STORE_DEFAULT_CATEGORY.get(retailer.domain, "")


def robots_allows(retailer: Retailer) -> bool:
    """True unless the store's robots.txt disallows /products.json for our bot."""
    from .jobs import UA, fetch
    base = retailer.feed_url.rstrip("/") if retailer.feed_url else f"https://{retailer.domain}"
    try:
        text = fetch(f"{base}/robots.txt").text
    except httpx.HTTPStatusError:
        return True  # no robots.txt: nothing is disallowed
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(text.splitlines())
    return rp.can_fetch(UA, f"{base}/products.json")


def public_feed_stores():
    """(name, domain, categories) of the stores whose Shopify product list answered."""
    return [(n, d, c) for n, d, c, tested, _ in PROSPECTS if tested]


def enable_public_feeds(db, domains: list[str] | None = None) -> str:
    """Make the public-feed stores live: active, read from their public product list,
    never marked verified or given perks the store hasn't confirmed."""
    wanted = [s for s in public_feed_stores() if not domains or s[1] in domains]
    added = updated = 0
    for name, dom, cats in wanted:
        r = db.scalar(select(Retailer).where(Retailer.domain == dom))
        if r and r.is_sample:
            # A sample store with the same domain: turn it into the real one, keeping no sample data.
            remove_sample_data(db, only=[r])
            r = None
        if not r:
            slug, i = slugify(name), 2
            while db.scalar(select(Retailer.id).where(Retailer.slug == slug)):
                slug, i = f"{slugify(name)}-{i}", i + 1
            r = Retailer(name=name, slug=slug, domain=dom)
            db.add(r)
            added += 1
        elif r.public_feed:
            continue  # already live: keep any edits an admin made since
        else:
            updated += 1
        if r.status == "suspended":
            continue  # removed on the store's request: never re-enable automatically
        r.status = "active"
        r.public_feed = True
        r.is_sample = False
        r.feed_method = "shopify"
        r.verified = False
        r.trust_score = None
        r.cod_available = False
        r.open_parcel = False
        r.bank_partners = None
        r.bnpl_partners = None
        r.description = f"Sells {cats.lower()}. Prices are read from the store's public website."
        r.verification_notes = ("Public feed: prices read from the store's public Shopify product list "
                                "(/products.json). No data agreement; not verified.")
        db.flush()
        r.trust_score = None  # the column default (9.0) fills it on insert; a public store has none
    db.commit()
    return f"{added} stores added and {updated} updated as public-feed stores"


def remove_sample_data(db, only: list[Retailer] | None = None) -> str:
    """Delete the simulated stores, their offers and price history, and products that only
    they sold. Real stores and their products are untouched."""
    stores = only if only is not None else list(db.scalars(select(Retailer).where(Retailer.is_sample.is_(True))))
    if not stores:
        return "no sample stores found"
    ids = [r.id for r in stores]
    offer_ids = select(Offer.id).where(Offer.retailer_id.in_(ids))
    variant_ids = {v for (v,) in db.execute(select(Offer.variant_id).where(Offer.retailer_id.in_(ids)))
                   if v is not None}
    db.execute(delete(PriceHistory).where(PriceHistory.offer_id.in_(offer_ids)))
    db.execute(delete(MatchCandidate).where(MatchCandidate.offer_id.in_(offer_ids)))
    n_offers = db.execute(delete(Offer).where(Offer.retailer_id.in_(ids))).rowcount
    product_ids = {p for (p,) in db.execute(select(Variant.product_id).where(Variant.id.in_(variant_ids)))}
    n_products = 0
    for pid in product_ids:
        still_sold = db.scalar(select(func.count()).select_from(Offer).join(Variant, Offer.variant_id == Variant.id)
                               .where(Variant.product_id == pid))
        if not still_sold:
            p = db.get(Product, pid)
            if p:
                db.delete(p)
                n_products += 1
    for r in stores:
        db.delete(r)
    db.commit()
    return f"removed {len(stores)} sample stores, {n_offers} offers and {n_products} products"
