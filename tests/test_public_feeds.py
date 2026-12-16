"""Real prices from stores' public Shopify product lists (app/public_feeds.py)."""
import json

import httpx
import pytest
from sqlalchemy import select

from app import jobs
from app.demo import seed as seed_sample
from app.models import Offer, Product, Retailer
from app.public_feeds import category_for, enable_public_feeds, remove_sample_data

ROBOTS_OK = "User-agent: *\nDisallow: /cart\nDisallow: /checkout\n"
ROBOTS_BLOCK = "User-agent: *\nDisallow: /products.json\n"

PAGE = {"products": [
    {"title": "Graphic Tee", "handle": "graphic-tee", "vendor": "Outfitters", "product_type": "Men T-Shirts",
     "tags": ["men", "summer"], "options": [{"name": "Size"}],
     "images": [{"src": "https://cdn.shopify.com/tee.jpg"}],
     "variants": [
         {"id": 11, "sku": "TEE-S", "title": "S", "option1": "S", "price": "1990.00",
          "compare_at_price": "2990.00", "available": True},
         {"id": 12, "sku": "TEE-M", "title": "M", "option1": "M", "price": "1990.00",
          "compare_at_price": None, "available": False}]},
    {"title": "Block Heel Sandals", "handle": "block-heel", "vendor": "Outfitters", "product_type": "",
     "tags": [], "options": [{"name": "Size"}], "images": [],
     "variants": [{"id": 21, "sku": "SND-38", "title": "38", "option1": "38", "price": "3490.00",
                   "compare_at_price": "3490.00", "available": True}]},
]}


def fake_fetch(robots):
    def fetch(url, retries=3):
        req = httpx.Request("GET", url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text=robots, request=req)
        if "page=1" in url:
            return httpx.Response(200, text=json.dumps(PAGE), request=req)
        return httpx.Response(200, text='{"products": []}', request=req)
    return fetch


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(jobs.time, "sleep", lambda s: None)


def test_category_for_shopify_products():
    r = Retailer(domain="limelight.pk")
    assert category_for(r, {"title": "Leather Khussa", "product_type": "Footwear"}) == "Shoes"
    assert category_for(r, {"title": "3 Piece Lawn", "tags": ["Unstitched"]}) == "Unstitched Fabric"
    assert category_for(r, {"title": "Printed Kurta", "tags": "Women, Pret"}) == "Women's Clothing"
    assert category_for(r, {"title": "Basic Polo", "product_type": "Men Polo"}) == "Men's Clothing"
    assert category_for(r, {"title": "Leather Wallet"}) == ""
    assert category_for(r, {"title": "Embroidered Shirt"}) == "Women's Clothing"  # store default


def test_public_feed_import_creates_real_offers(db, client, monkeypatch, no_sleep):
    monkeypatch.setattr(jobs, "fetch", fake_fetch(ROBOTS_OK))
    print(enable_public_feeds(db, ["outfitters.com.pk"]))
    r = db.scalar(select(Retailer).where(Retailer.domain == "outfitters.com.pk"))
    assert r.status == "active" and r.public_feed and not r.verified and r.trust_score is None
    run = jobs.run_feed(db, r)
    assert run.rows_ok == 3, [x.reasons for x in run.rejects]
    offers = db.scalars(select(Offer).where(Offer.retailer_id == r.id)).all()
    by_sku = {o.retailer_sku: o for o in offers}
    assert float(by_sku["TEE-S"].original_price) == 2990.0  # compare_at_price above price = store's "was"
    assert by_sku["TEE-M"].original_price is None and by_sku["TEE-M"].stock_status == "out_of_stock"
    assert by_sku["SND-38"].original_price is None  # compare_at equal to price is not a sale
    tee = db.scalar(select(Product).where(Product.title.like("Graphic Tee%")))
    assert tee.category.name == "Men's Clothing"
    sandals = db.scalar(select(Product).where(Product.title.like("Block Heel Sandals%")))
    assert sandals.category.name == "Shoes"
    page = client.get(f"/p/{tee.slug}").text
    assert "From store website" in page and "Sample price" not in page
    # A second run updates in place instead of creating duplicates.
    jobs.run_feed(db, r)
    assert db.scalar(select(Product.id).where(Product.title.like("Graphic Tee%")).limit(2)) == tee.id
    assert len(db.scalars(select(Offer).where(Offer.retailer_id == r.id)).all()) == 3


def test_robots_txt_block_stops_import(db, monkeypatch, no_sleep):
    monkeypatch.setattr(jobs, "fetch", fake_fetch(ROBOTS_BLOCK))
    enable_public_feeds(db, ["breakout.com.pk"])
    r = db.scalar(select(Retailer).where(Retailer.domain == "breakout.com.pk"))
    with pytest.raises(PermissionError):
        jobs.run_feed(db, r)


def test_shopify_without_permission_or_public_flag_is_refused(db):
    r = Retailer(name="X", slug="x", domain="x.pk", status="active", feed_method="shopify")
    db.add(r)
    db.commit()
    with pytest.raises(PermissionError):
        jobs.run_feed(db, r)


def test_remove_sample_data_keeps_real_stores(db, monkeypatch, no_sleep):
    seed_sample(db)
    monkeypatch.setattr(jobs, "fetch", fake_fetch(ROBOTS_OK))
    enable_public_feeds(db, ["outfitters.com.pk"])  # the sample catalog has an Outfitters store too
    real = db.scalar(select(Retailer).where(Retailer.domain == "outfitters.com.pk"))
    assert real.public_feed and not real.is_sample
    jobs.run_feed(db, real)
    print(remove_sample_data(db))
    assert not db.scalars(select(Retailer).where(Retailer.is_sample.is_(True))).all()
    assert db.scalars(select(Offer).where(Offer.retailer_id == real.id)).all()
    assert db.scalar(select(Product).where(Product.title.like("Graphic Tee%")))
    for p in db.scalars(select(Product)).all():  # every product left is sold by a real store
        assert any(v.offers for v in p.variants), p.title
