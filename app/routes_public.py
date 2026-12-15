import secrets
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .config import settings
from .filters import GROUP_ORDER
from .db import get_db
from .importer import host_allowed
from .mailer import send_email
from .models import (Category, ClickEvent, ContactMessage, Offer, PriceAlert, PriceReport, Product,
                     ProductView, Retailer, SearchLog, User, Variant)
from .pakistan_market import (BANK_CARDS, PTA_DEVICE_PRESETS, ai_buy_verdict, calculate_installments,
                              estimate_pta_tax, net_price_with_card)
from .security import hash_password, looks_like_bot, require_csrf, session_id
from .services import (DEFAULT_KEYS, bank_card_deals, card_for, deal_quality, facets, offer_deal_audit,
                       offers_for_variant, price_history, search_products, smart_budget_advisor,
                       rate_board, sort_cards, sponsored_for, top_price_drops)
from .web import current_user, flash, redirect, render

router = APIRouter()


def _dec(v):
    try:
        return Decimal(str(v).replace(",", "")) if v not in (None, "") else None
    except InvalidOperation:
        return None



def _real_drops(db, deals, limit, max_rates=6):
    """Keep only products that are in stock and genuinely below their own 30-day typical price,
    so a "price drops" list never shows a usual-price or sold-out row."""
    out, boards = [], {}
    for d in deals:
        b = rate_board(db, d["card"], max_rates=max_rates)
        if not b or b["low"] is None or not b["deal"] or b["deal"]["score"] < 85:
            continue
        out.append(d)
        boards[d["card"].product.id] = b
        if len(out) >= limit:
            break
    return out, boards

@router.get("/")
def home(request: Request, db: Session = Depends(get_db), _u=Depends(current_user)):
    cats = db.scalars(select(Category).order_by(Category.name)).all()
    groups = {}
    for c in cats:
        groups.setdefault(c.group or "Other", []).append(c)
    groups = sorted(groups.items(), key=lambda g: GROUP_ORDER.index(g[0]) if g[0] in GROUP_ORDER else 99)
    retailers = db.scalars(select(Retailer).where(Retailer.status == "active", Retailer.verified)
                           .order_by(Retailer.name)).all()
    popular, _, _ = search_products(db, "", limit=10)
    deals, boards = _real_drops(db, top_price_drops(db, limit=12), limit=4, max_rates=4)
    stores_live = db.scalar(select(func.count()).select_from(Retailer).where(Retailer.status == "active")) or 0
    products_live = db.scalar(select(func.count()).select_from(Product)) or 0
    return render(request, "home.html", {"categories": cats, "groups": groups, "retailers": retailers,
                                         "popular": popular, "deals": deals, "bank_cards": BANK_CARDS,
                                         "boards": boards, "stores_live": stores_live,
                                         "products_live": products_live})


@router.get("/deals")
def deals_page(request: Request, cat: str = "", db: Session = Depends(get_db), _u=Depends(current_user)):
    all_deals = top_price_drops(db, limit=48)
    if cat:
        all_deals = [d for d in all_deals if d["card"].product.category and d["card"].product.category.slug == cat]
    all_deals, boards = _real_drops(db, all_deals, limit=24)
    cats = db.scalars(select(Category).order_by(Category.name)).all()
    return render(request, "deals.html", {"deals": all_deals, "boards": boards, "categories": cats,
                                          "current_cat": cat})


@router.get("/compare")
def compare_page(request: Request, ids: str = "", db: Session = Depends(get_db), _u=Depends(current_user)):
    raw_ids = [x.strip() for x in ids.split(",") if x.strip().isdigit()]
    if not raw_ids:
        raw_ids = [str(x) for x in request.query_params.getlist("id") if str(x).isdigit()]
    pids = [int(x) for x in raw_ids[:4]]
    items = []
    spec_keys = []
    for pid in pids:
        p = db.scalar(select(Product).where(Product.id == pid)
                      .options(selectinload(Product.variants), selectinload(Product.category)))
        if not p:
            continue
        all_offers = []
        for v in p.variants:
            all_offers.extend(offers_for_variant(db, v))
        c = card_for(p, all_offers)
        best_v = p.variants[0] if p.variants else None
        hist = price_history(db, best_v) if best_v else []
        dq = deal_quality(c.lowest, hist)
        items.append({"p": p, "card": c, "deal": dq, "variant": best_v})
        for k in (p.specs or {}).keys():
            if k not in spec_keys:
                spec_keys.append(k)
    popular, _, _ = search_products(db, "", limit=12)
    return render(request, "compare.html", {"items": items, "spec_keys": spec_keys, "popular": popular,
                                            "selected_ids": pids})


@router.get("/search")
def search(request: Request, q: str = "", db: Session = Depends(get_db), _u=Depends(current_user)):
    return _listing(request, db, q=q, category=None)


@router.get("/c/{slug}")
def category(slug: str, request: Request, db: Session = Depends(get_db), _u=Depends(current_user)):
    cat = db.scalar(select(Category).where(Category.slug == slug))
    if not cat:
        raise HTTPException(404)
    return _listing(request, db, q="", category=cat)


def _int(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _listing(request, db, *, q, category):
    qp = request.query_params
    page = max(_int(qp.get("page"), 1), 1)
    per = 24
    sort = qp.get("sort") or "relevance"
    store = _int(qp.get("store"))
    brands = [b for b in qp.getlist("brand") if b]
    # which filters to offer: the category's list, or a general set when searching everywhere
    all_cards, _, _ = search_products(db, q, category=category, limit=10000)
    keys = (category.filter_specs if category and category.filter_specs else None)
    if not keys:
        cats = {c.product.category.slug for c in all_cards if c.product.category}
        keys = (db.scalar(select(Category).where(Category.slug == next(iter(cats)))).filter_specs
                if len(cats) == 1 else DEFAULT_KEYS)
    chosen = {k: [v for v in qp.getlist(k) if v] for k in keys}
    chosen = {k: v for k, v in chosen.items() if v}
    kw = dict(category=category, retailer_id=store, min_price=_dec(qp.get("min")),
              max_price=_dec(qp.get("max")), in_stock=qp.get("stock") == "1", spec_filters=chosen)
    cards, total, fuzzy = [], 0, False
    for b in (brands or [None]):  # brands are OR'd
        cs, _, fz = search_products(db, q, brand=b, sort=sort, limit=10000, **kw)
        cards += cs
        fuzzy = fuzzy or fz
    if len(brands) > 1:
        cards = sort_cards(cards, q, sort)
    total = len(cards)
    cards = cards[(page - 1) * per: page * per]
    boards = {c.product.id: rate_board(db, c) for c in cards}
    if q and page == 1:
        db.add(SearchLog(query=q[:300], results=total, session_id=session_id(request)))
        db.commit()
    retailers = db.scalars(select(Retailer).where(Retailer.status == "active").order_by(Retailer.name)).all()
    sponsored = sponsored_for(db, category_id=category.id) if category else []
    active = [(k, v) for k, vals in chosen.items() for v in vals] + [("brand", b) for b in brands]
    base_qs = [(k, v) for k, v in qp.multi_items() if k != "page"]
    return render(request, "listing.html", {
        "q": q, "category": category, "cards": cards, "boards": boards, "total": total, "fuzzy": fuzzy,
        "facets": facets(all_cards, keys), "retailers": retailers, "sponsored": sponsored,
        "page": page, "pages": (total + per - 1) // per, "chosen": chosen, "brands": brands, "active": active,
        "base_qs": base_qs,
        "f": {"store": store, "min": qp.get("min", ""), "max": qp.get("max", ""), "stock": qp.get("stock") == "1",
              "sort": sort}})


@router.get("/p/{slug}")
def product(slug: str, request: Request, v: int | None = None, sort: str = "delivered", ref: str = "", cond: str = "",
            card: str = "", db: Session = Depends(get_db), _u=Depends(current_user)):
    p = db.scalar(select(Product).where(Product.slug == slug)
                  .options(selectinload(Product.variants), selectinload(Product.category)))
    if not p:
        raise HTTPException(404)
    variants = sorted(p.variants, key=lambda x: (len(x.storage or ""), x.storage or "", x.colour or ""))
    # default to the variant with the most offers
    counts = {x.id: len(offers_for_variant(db, x)) for x in variants}
    variant = next((x for x in variants if x.id == v), None) or (
        max(variants, key=lambda x: counts[x.id]) if variants else None)
    offers = offers_for_variant(db, variant, sort=sort if sort != "net_card" else "delivered") if variant else []
    # never rank new against used/refurbished: one condition at a time
    conditions = sorted({o.condition for o in offers}, key=lambda c: (c != "new", c))
    cond = cond if cond in conditions else (conditions[0] if conditions else "new")
    offers = [o for o in offers if o.condition == cond]
    card_slug = card.lower().strip() if card.lower().strip() in BANK_CARDS else ""
    net_calcs = {o.id: net_price_with_card(o, card_slug) for o in offers}
    if sort == "net_card" or card_slug:
        offers = sorted(
            offers,
            key=lambda o: (
                1 if o.stock_status == "out_of_stock" else 0,
                net_calcs[o.id]["net_delivered_price"]
                if net_calcs[o.id]["net_delivered_price"] is not None
                else net_calcs[o.id]["net_item_price"],
            ),
        )
    pickers = variant_pickers(variants, variant, counts)
    hist = price_history(db, variant) if variant else []
    in_stock = [o for o in offers if o.stock_status != "out_of_stock"]
    current_low = min((o.price for o in in_stock), default=None)
    net_low = min((net_calcs[o.id]["net_item_price"] for o in in_stock), default=current_low)
    dq = deal_quality(current_low, hist)
    verdict = ai_buy_verdict(current_low, dq, len(in_stock))
    audits = {o.id: offer_deal_audit(o, dq) for o in offers}
    cat_slug = p.category.slug if p.category else None
    installments = calculate_installments(current_low, cat_slug) if current_low else []

    # Non-PTA Landed Cost Intelligence
    pta_info = None
    if variant and variant.region and "non-pta" in variant.region.lower() and current_low:
        tax = estimate_pta_tax(title=p.title)
        pta_sibling_low = None
        for sv in variants:
            if sv.id != variant.id and sv.region and "pta approved" in sv.region.lower() and sv.storage == variant.storage:
                s_offs = [so for so in offers_for_variant(db, sv) if so.stock_status != "out_of_stock"]
                if s_offs:
                    pta_sibling_low = min(so.price for so in s_offs)
                    break
        pta_info = {
            **tax,
            "landed_passport": current_low + tax["passport_tax"],
            "landed_cnic": current_low + tax["cnic_tax"],
            "official_pta_low": pta_sibling_low,
        }

    best_store = in_stock[0].retailer.name if in_stock else settings.SITE_NAME
    wa_text = (
        f"🔥 *{p.title}* ({variant.label if variant else 'Standard'})\n"
        f"💰 Lowest Verified Price: Rs {int(current_low):,} at {best_store}\n"
        f"{'✅ ' + dq['label'] + ' (Score ' + str(dq['score']) + '/100)\n' if dq else ''}"
        f"🔗 Compare live offers: {settings.BASE_URL}/p/{p.slug}?v={variant.id if variant else ''}"
        if current_low
        else f"Compare {p.title} on {settings.SITE_NAME}: {settings.BASE_URL}/p/{p.slug}"
    )
    wa_url = f"https://wa.me/?text={quote(wa_text)}"

    db.add(ProductView(product_id=p.id, session_id=session_id(request), from_search=(ref == "search")))
    db.commit()
    return render(request, "product.html", {
        "p": p, "variants": variants, "variant": variant, "counts": counts, "offers": offers, "sort": sort,
        "history": hist, "deal": dq, "verdict": verdict, "audits": audits, "current_low": current_low,
        "net_low": net_low, "net_calcs": net_calcs, "selected_card": card_slug, "bank_cards": BANK_CARDS,
        "installments": installments, "pta_info": pta_info, "wa_url": wa_url,
        "is_saved": p.id in (request.session.get("watchlist") or []),
        "sponsored": sponsored_for(db, variant=variant) if variant else [],
        "card": card_for(p, offers),
        "pickers": pickers, "conditions": conditions, "cond": cond,
        "suggest": int(current_low * Decimal("0.95") // 100 * 100) if current_low else None})


PICK_ATTRS = [("colour", "Colour"), ("size", "Size"), ("storage", "Storage"), ("ram", "RAM"), ("region", "PTA / region")]


def variant_pickers(variants, current, counts):
    """One row of choices per attribute that differs between variants
    (e.g. Colour and Size). Each choice links to the variant that keeps the
    other current attributes; if that combination doesn't exist it links to
    the closest one and is shown faded."""
    from .filters import value_sort_key
    if not current or len(variants) < 2:
        return []
    rows = []
    for attr, label in PICK_ATTRS:
        values = {getattr(v, attr) for v in variants if getattr(v, attr)}
        if len(values) < 2:
            continue
        choices = []
        for val in sorted(values, key=lambda x: value_sort_key(attr, x)):
            same = [v for v in variants if getattr(v, attr) == val]
            exact = [v for v in same if all(getattr(v, a) == getattr(current, a) for a, _ in PICK_ATTRS if a != attr)]
            target = max(exact or same, key=lambda v: counts.get(v.id, 0))
            choices.append((val, target.id, val == getattr(current, attr),
                            bool(exact) and counts.get(target.id, 0) > 0))
        rows.append((label, choices))
    return rows


@router.get("/go/{offer_id}")
def go(offer_id: int, request: Request, src: str = "product", db: Session = Depends(get_db)):
    """Outbound redirect. Counts the click and only redirects to the offer's
    own URL when its host is the retailer's allow-listed domain."""
    o = db.get(Offer, offer_id)
    if not o or not o.active or o.retailer.status != "active":
        raise HTTPException(404)
    if not host_allowed(o.product_url, o.retailer.domain):
        raise HTTPException(400, "This link is not allowed.")
    db.add(ClickEvent(offer_id=o.id, retailer_id=o.retailer_id, session_id=session_id(request),
                      source=src[:60], referrer=(request.headers.get("referer") or "")[:500],
                      sponsored=(src == "sponsored"),
                      is_bot=looks_like_bot(request.headers.get("user-agent"))))
    db.commit()
    url = o.product_url
    if o.retailer.affiliate_status == "approved" and o.retailer.affiliate_param:
        url += ("&" if "?" in url else "?") + o.retailer.affiliate_param
    return RedirectResponse(url, status_code=302, headers={"X-Robots-Tag": "noindex"})


@router.get("/store/{slug}")
def store(slug: str, request: Request, db: Session = Depends(get_db), _u=Depends(current_user)):
    r = db.scalar(select(Retailer).where(Retailer.slug == slug, Retailer.status == "active"))
    if not r:
        raise HTTPException(404)
    cards, total, _ = search_products(db, "", retailer_id=r.id, limit=24)
    return render(request, "store.html", {"r": r, "cards": cards, "total": total})


@router.get("/stores")
def stores(request: Request, c: str = "", db: Session = Depends(get_db), _u=Depends(current_user)):
    rs = db.scalars(select(Retailer).where(Retailer.status == "active").order_by(Retailer.verified.desc(),
                                                                                  Retailer.name)).all()
    counts = dict(db.execute(select(Offer.retailer_id, func.count()).where(Offer.active)
                             .group_by(Offer.retailer_id)).all())
    # which categories each store sells, from its live offers
    rows = db.execute(select(Offer.retailer_id, Category.id).join(Variant, Variant.id == Offer.variant_id)
                      .join(Product, Product.id == Variant.product_id).join(Category, Category.id == Product.category_id)
                      .where(Offer.active, Offer.match_status == "matched").distinct()).all()
    cats = {x.id: x for x in db.scalars(select(Category).order_by(Category.name))}
    store_cats = {}
    for rid, cid in rows:
        store_cats.setdefault(rid, []).append(cats[cid])
    current = next((x for x in cats.values() if x.slug == c), None)
    if current:
        rs = [r for r in rs if current in store_cats.get(r.id, [])]
    used = sorted({x for v in store_cats.values() for x in v}, key=lambda x: (
        GROUP_ORDER.index(x.group) if x.group in GROUP_ORDER else 99, x.name))
    return render(request, "stores.html", {"retailers": rs, "counts": counts, "store_cats": store_cats,
                                           "cats": used, "current": current})


# ---------------------------------------------------------------- alerts

@router.post("/alerts", dependencies=[Depends(require_csrf)])
def create_alert(request: Request, variant_id: int = Form(...), email: str = Form(...),
                 target_price: str = Form(...), consent: str = Form(""), db: Session = Depends(get_db)):
    v = db.get(Variant, variant_id)
    target = _dec(target_price)
    email = email.strip().lower()
    if not v or not target or "@" not in email or not consent:
        flash(request, "Please enter a valid email, a target price and tick the consent box.", "err")
        return redirect(f"/p/{v.product.slug}" if v else "/")
    a = PriceAlert(email=email, variant_id=v.id, target_price=target, token=secrets.token_urlsafe(24))
    db.add(a)
    db.flush()
    send_email(db, email, f"Confirm your price alert for {v.product.title}",
               f"Please confirm you want an email when {v.product.title} ({v.label}) drops to "
               f"Rs {target:,.0f} or less:\n{settings.BASE_URL}/alerts/confirm/{a.token}\n\n"
               f"If you did not ask for this, ignore this email.")
    db.commit()
    flash(request, "Almost done: check your email and click the confirmation link.")
    return redirect(f"/p/{v.product.slug}?v={v.id}")


@router.get("/alerts/confirm/{token}")
def confirm_alert(token: str, request: Request, db: Session = Depends(get_db)):
    a = db.scalar(select(PriceAlert).where(PriceAlert.token == token))
    if not a:
        raise HTTPException(404)
    a.confirmed = True
    db.commit()
    flash(request, "Price alert confirmed. We'll email you when the price drops.")
    return redirect(f"/p/{a.variant.product.slug}?v={a.variant_id}")


@router.get("/alerts/unsubscribe/{token}")
def unsubscribe(token: str, request: Request, db: Session = Depends(get_db)):
    a = db.scalar(select(PriceAlert).where(PriceAlert.token == token))
    if a:
        a.active = False
        db.commit()
    return render(request, "pages/message.html", {"title": "Unsubscribed",
                                                   "body": "You will not get this price alert any more."})


# ---------------------------------------------------------------- reports, contact, merchant signup

@router.post("/report", dependencies=[Depends(require_csrf)])
def report(request: Request, offer_id: int = Form(...), reason: str = Form(...), note: str = Form(""),
           email: str = Form(""), db: Session = Depends(get_db)):
    o = db.get(Offer, offer_id)
    if not o:
        raise HTTPException(404)
    if reason not in {"wrong_price", "out_of_stock", "wrong_product", "other"}:
        reason = "other"
    db.add(PriceReport(offer_id=o.id, reason=reason, note=note[:2000], email=email[:200] or None))
    db.commit()
    flash(request, "Thank you. Our team will check this offer.")
    slug = o.variant.product.slug if o.variant else ""
    return redirect(f"/p/{slug}?v={o.variant_id}" if slug else "/")


@router.get("/contact")
def contact_page(request: Request, kind: str = "contact", _u=Depends(current_user)):
    return render(request, "pages/contact.html", {"kind": kind})


@router.post("/contact", dependencies=[Depends(require_csrf)])
def contact(request: Request, kind: str = Form("contact"), name: str = Form(""), email: str = Form(...),
            message: str = Form(...), db: Session = Depends(get_db)):
    if kind not in {"contact", "correction", "takedown"}:
        kind = "contact"
    db.add(ContactMessage(kind=kind, name=name[:160], email=email[:200], message=message[:5000]))
    db.commit()
    flash(request, "Message received. We usually reply within 2 working days.")
    return redirect("/contact")


@router.get("/merchants")
def merchants(request: Request, _u=Depends(current_user)):
    return render(request, "pages/merchants.html")


@router.post("/merchants/apply", dependencies=[Depends(require_csrf)])
def merchant_apply(request: Request, store_name: str = Form(...), domain: str = Form(...),
                   city: str = Form(""), contact_name: str = Form(""), email: str = Form(...),
                   phone: str = Form(""), password: str = Form(...), agree: str = Form(""),
                   db: Session = Depends(get_db)):
    from .text import slugify
    domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").split("/")[0]
    email = email.strip().lower()
    err = None
    if not agree:
        err = "Please accept the merchant data agreement."
    elif len(password) < 10:
        err = "Password must be at least 10 characters."
    elif db.scalar(select(User).where(User.email == email)):
        err = "An account with this email already exists. Please log in."
    elif "." not in domain:
        err = "Please enter your store's website domain, e.g. mystore.pk"
    if err:
        flash(request, err, "err")
        return redirect("/merchants#apply")
    slug, i = slugify(store_name), 2
    while db.scalar(select(Retailer.id).where(Retailer.slug == slug)):
        slug, i = f"{slugify(store_name)}-{i}", i + 1
    r = Retailer(name=store_name.strip(), slug=slug, domain=domain, city=city or None, email=email,
                 phone=phone or None, status="pending", feed_method="csv",
                 permission_reference=f"Merchant self-signup, data agreement accepted by {email}")
    db.add(r)
    db.flush()
    db.add(User(email=email, name=contact_name or None, password_hash=hash_password(password),
                role="merchant", retailer_id=r.id))
    db.add(ContactMessage(kind="merchant_application", name=contact_name, email=email,
                          message=f"New store application: {store_name} ({domain}), {city}, {phone}"))
    db.commit()
    flash(request, "Application received! Log in to upload your products while we verify your store.")
    return redirect("/login")


# ---------------------------------------------------------------- static pages, language, SEO

PAGES = {"about": "About", "how-prices-are-checked": "How prices are checked", "privacy": "Privacy policy",
         "terms": "Terms of use", "affiliate-disclosure": "Affiliate disclosure",
         "merchant-agreement": "Merchant data agreement"}


@router.get("/page/{name}")
def page(name: str, request: Request, _u=Depends(current_user)):
    if name not in PAGES:
        raise HTTPException(404)
    return render(request, f"pages/{name}.html", {"title": PAGES[name]})


@router.get("/lang/{code}")
def lang(code: str, request: Request):
    request.session["lang"] = "ur" if code == "ur" else "en"
    back = request.headers.get("referer") or "/"
    return redirect(back if back.startswith(settings.BASE_URL) or back.startswith("/") else "/")


@router.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return (f"User-agent: *\nDisallow: /admin\nDisallow: /merchant\nDisallow: /go/\nDisallow: /alerts/\n"
            f"Sitemap: {settings.BASE_URL}/sitemap.xml\n")


@router.get("/bank-deals")
def bank_deals_page(request: Request, card: str = "hbl", cat: str = "", db: Session = Depends(get_db),
                    _u=Depends(current_user)):
    card_slug = card.lower().strip() if card.lower().strip() in BANK_CARDS else "hbl"
    deals = bank_card_deals(db, card_slug=card_slug, category_slug=cat, limit=36)
    cats = db.scalars(select(Category).order_by(Category.name)).all()
    return render(request, "bank_deals.html", {
        "bank_cards": BANK_CARDS, "selected_card": BANK_CARDS[card_slug], "card_slug": card_slug,
        "deals": deals, "categories": cats, "current_cat": cat,
    })


@router.get("/pta-calculator")
def pta_calculator_page(request: Request, preset: str = "iphone-15", usd: str = "", device_price: str = "",
                        db: Session = Depends(get_db), _u=Depends(current_user)):
    chosen_preset = next((x for x in PTA_DEVICE_PRESETS if x["slug"] == preset), None)
    usd_val = None
    title_hint = ""
    if usd.strip():
        try:
            usd_val = max(10.0, float(usd.replace(",", "")))
        except ValueError:
            usd_val = 399.0
    elif chosen_preset:
        title_hint = chosen_preset["name"]
        usd_val = float(chosen_preset["usd"])
    else:
        usd_val = 699.0
    result = estimate_pta_tax(usd_value=usd_val, title=title_hint)
    dev_pkr = _dec(device_price)
    # Also fetch live smartphones from catalog that have Non-PTA variants
    phone_cat = db.scalar(select(Category).where(Category.slug == "mobile-phones"))
    phone_cards, _, _ = search_products(db, "", category=phone_cat, in_stock=True, limit=12)
    return render(request, "pta_calculator.html", {
        "presets": PTA_DEVICE_PRESETS, "selected_preset": preset if not usd.strip() else "",
        "usd": usd or (str(chosen_preset["usd"]) if chosen_preset else "699"),
        "device_price": device_price, "dev_pkr": dev_pkr, "result": result,
        "phones": phone_cards,
    })


@router.get("/installments")
def installments_page(request: Request, monthly: str = "15000", cat: str = "", provider: str = "",
                      db: Session = Depends(get_db), _u=Depends(current_user)):
    max_monthly = _dec(monthly) or Decimal("15000")
    cat_obj = db.scalar(select(Category).where(Category.slug == cat)) if cat else None
    cards, _, _ = search_products(db, "", category=cat_obj, in_stock=True, limit=200)
    eligible = []
    for c in cards:
        if not c.lowest:
            continue
        plans = calculate_installments(c.lowest, c.product.category.slug if c.product.category else None)
        if provider:
            plans = [pl for pl in plans if provider.lower() in pl["provider"].lower()]
        affordable = [pl for pl in plans if pl["monthly"] <= max_monthly]
        if affordable:
            best_plan = min(affordable, key=lambda x: x["monthly"])
            eligible.append({"card": c, "best_plan": best_plan, "plans": affordable})
    eligible.sort(key=lambda x: -float(x["card"].lowest or 0))
    cats = db.scalars(select(Category).order_by(Category.name)).all()
    return render(request, "installments.html", {
        "monthly": int(max_monthly), "cat": cat, "provider": provider,
        "items": eligible[:36], "categories": cats,
    })


@router.get("/advisor")
def advisor_page(request: Request, budget: str = "120000", cat: str = "mobile-phones",
                 priority: str = "value", card: str = "", db: Session = Depends(get_db),
                 _u=Depends(current_user)):
    b_val = _dec(budget)
    picks = smart_budget_advisor(db, budget_pkr=b_val, category_slug=cat, priority=priority,
                                 card_slug=card, limit=6)
    cats = db.scalars(select(Category).order_by(Category.name)).all()
    return render(request, "advisor.html", {
        "budget": budget, "cat": cat, "priority": priority, "card_slug": card,
        "bank_cards": BANK_CARDS, "categories": cats, "picks": picks,
    })


@router.get("/watchlist")
def watchlist_page(request: Request, db: Session = Depends(get_db), _u=Depends(current_user)):
    ids = [int(x) for x in (request.session.get("watchlist") or []) if str(x).isdigit()]
    cards = []
    for pid in ids:
        p = db.scalar(select(Product).where(Product.id == pid)
                      .options(selectinload(Product.variants), selectinload(Product.category)))
        if not p:
            continue
        all_offers = []
        for v in p.variants:
            all_offers.extend(offers_for_variant(db, v))
        if all_offers:
            cards.append(card_for(p, all_offers))
    wa_lines = ["🛍 *My Saved Watchlist on SaleRadar*"]
    for c in cards:
        wa_lines.append(f"• {c.product.title}: Rs {int(c.lowest):,} ({settings.BASE_URL}/p/{c.product.slug})")
    wa_share = f"https://wa.me/?text={quote(chr(10).join(wa_lines))}" if cards else ""
    return render(request, "watchlist.html", {"cards": cards, "wa_share": wa_share})


@router.post("/watchlist/toggle", dependencies=[Depends(require_csrf)])
def watchlist_toggle(request: Request, product_id: int = Form(...), next_url: str = Form("")):
    wl = [int(x) for x in (request.session.get("watchlist") or []) if str(x).isdigit()]
    if product_id in wl:
        wl.remove(product_id)
        flash(request, "Removed from your Saved Watchlist.")
    else:
        wl.insert(0, product_id)
        wl = wl[:30]
        flash(request, "Saved to your Watchlist!")
    request.session["watchlist"] = wl
    back = next_url if next_url.startswith("/") and not next_url.startswith("//") else (request.headers.get("referer") or "/watchlist")
    return redirect(back if back.startswith(settings.BASE_URL) or back.startswith("/") else "/watchlist")


@router.get("/sitemap.xml")
def sitemap(db: Session = Depends(get_db)):
    urls = [
        f"{settings.BASE_URL}/", f"{settings.BASE_URL}/deals", f"{settings.BASE_URL}/bank-deals",
        f"{settings.BASE_URL}/pta-calculator", f"{settings.BASE_URL}/installments",
        f"{settings.BASE_URL}/advisor", f"{settings.BASE_URL}/compare", f"{settings.BASE_URL}/stores",
    ]
    urls += [f"{settings.BASE_URL}/c/{s}" for s in db.scalars(select(Category.slug))]
    urls += [f"{settings.BASE_URL}/p/{s}" for s in db.scalars(select(Product.slug))]
    urls += [f"{settings.BASE_URL}/store/{s}" for s in
             db.scalars(select(Retailer.slug).where(Retailer.status == "active"))]
    urls += [f"{settings.BASE_URL}/page/{n}" for n in PAGES]
    body = "".join(f"<url><loc>{escape(u)}</loc></url>" for u in urls)
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset '
                    f'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>',
                    media_type="application/xml")


@router.get("/healthz", response_class=PlainTextResponse)
def healthz(db: Session = Depends(get_db)):
    db.execute(select(1))
    return "ok"
