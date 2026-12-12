#!/usr/bin/env python3
"""
Fast, resumable upload for ONE scraper using GraphQL pre-scan + REST creation.
Usage: python scripts/fast_upload_one.py <scraper_id> [--live]
"""
import csv
import json
import os
import re
import sys
import time
import traceback
from urllib.parse import urlparse

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.shopify_transformer import (
    _build_cruise_format_tags,
    _build_kids_format_tags,
    _resolve_cats_for_transformer,
)
from core.tag_engine import build_mirage_description
from core.coach_exclusions import filter_coach_products

USE_TEST = "--test" in sys.argv
store_url = os.getenv("TEST_SHOPIFY_STORE_URL" if USE_TEST else "MAIN_SHOPIFY_STORE_URL", "").strip().rstrip("/")
token = os.getenv("TEST_SHOPIFY_ACCESS_TOKEN" if USE_TEST else "MAIN_SHOPIFY_ACCESS_TOKEN", "").strip()
store_name = "TEST" if USE_TEST else "MAIN"

if not store_url or not token:
    print(f"❌ {store_name} store secrets not configured")
    sys.exit(1)
if store_url.startswith("http"):
    store_url = store_url.split("://", 1)[1]

GQL_URL = f"https://{store_url}/admin/api/2026-10/graphql.json"
REST_BASE = f"https://{store_url}/admin/api/2026-10"
HEADERS = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}

# Reuse TCP connections to reduce HTTPS connection-pool errors on large uploads.
PART_RE = re.compile(r"-part-\d+$")
_BAD_DESC_RE = re.compile(r"\b404\b|404 error|Landing Page|Error Page|Non Edit|page not found|not found", re.IGNORECASE)
_UUID_SUFFIX_RE = re.compile(r"_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def base_handle(h): return PART_RE.sub("", h)


def _filename_key(url: str) -> str:
    if not url:
        return ""
    p = urlparse(url.strip())
    return p.path.split("/")[-1].lower()


def _sku_color_key(url: str) -> str:
    """Alo Yoga filenames are {sku}_{color_code}_...  Use that stable prefix."""
    name = _filename_key(url)
    if not name:
        return ""
    if "." in name:
        name = name.rsplit(".", 1)[0]
    name = _UUID_SUFFIX_RE.sub("", name)
    parts = name.split("_")
    if len(parts) >= 2:
        return f"{parts[0]}_{parts[1]}".lower()
    return name.lower()


def _link_variant_images(prod: dict, csv_product: dict, scraper_id: str | None = None):
    """Link source-declared variant images to already-created Shopify images.

    Match on image filename because Shopify re-hosts images and changes their
    domain/query string. Never create duplicate images during this repair.
    """
    product_id = prod.get("id")
    if not product_id:
        return {"linked": 0, "unmatched": []}

    images_by_key = {}
    images_by_color = {}
    for image in prod.get("images") or []:
        src = image.get("src") or ""
        key = _image_basename_key(src)
        if key and image.get("id"):
            images_by_key.setdefault(key, []).append(image["id"])
        color_key = _sku_color_key(src) if scraper_id == "aloyoga" else ""
        if color_key and image.get("id"):
            images_by_color.setdefault(color_key, []).append(image["id"])
    variants_by_sku = {
        (variant.get("sku") or "").strip(): variant.get("id")
        for variant in prod.get("variants") or []
        if (variant.get("sku") or "").strip() and variant.get("id")
    }

    links = {}
    unmatched = []
    for variant in csv_product.get("variants") or []:
        sku = (variant.get("sku") or "").strip()
        source_image = (variant.get("variant_image") or "").strip()
        if not sku or not source_image:
            continue
        matches = images_by_key.get(_image_basename_key(source_image), [])
        if not matches and scraper_id == "aloyoga":
            # Shopify can omit one angle while retaining another image for the
            # same style/color. Link only when that color has one unique image.
            matches = images_by_color.get(_sku_color_key(source_image), [])
        variant_id = variants_by_sku.get(sku)
        if len(matches) != 1 or not variant_id:
            unmatched.append(sku)
            continue
        links.setdefault(matches[0], set()).add(variant_id)

    linked = 0
    for image_id, variant_ids in links.items():
        url = f"{REST_BASE}/products/{product_id}/images/{image_id}.json"
        for attempt in range(4):
            response = requests.put(
                url,
                headers=HEADERS,
                json={"image": {"id": image_id, "variant_ids": sorted(variant_ids)}},
                timeout=45,
            )
            if response.status_code == 429 and attempt < 3:
                try:
                    wait = float(response.headers.get("Retry-After", 2 ** attempt))
                except (TypeError, ValueError):
                    wait = 2 ** attempt
                time.sleep(max(wait, 1.0))
                continue
            if 500 <= response.status_code < 600 and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            response.raise_for_status()
            break
        linked += len(variant_ids)
        time.sleep(1.0)
    return {"linked": linked, "unmatched": unmatched}


def _is_bad_description(text: str) -> bool:
    if not text or len(text.strip()) < 20:
        return True
    return bool(_BAD_DESC_RE.search(text))


_MIRAGE_DESCRIPTION_MARKER = "Exclusively curated for Mirage Retail Collective."


def _description_for_upload(product: dict) -> str:
    """Preserve descriptions that already contain the rendered Mirage template."""
    body = str(product.get("body_html") or "").strip()
    if _MIRAGE_DESCRIPTION_MARKER.casefold() in body.casefold():
        return body
    gender = (product.get("gender") or "women").upper()
    return build_mirage_description(
        body,
        product.get("title", ""),
        product.get("vendor", "") or product.get("title", "").split()[0],
        gender,
    )


def _derive_product_type(title: str, raw_type: str) -> str:
    """Derive a Shopify product type from title when the CSV type is missing."""
    broad, slug = _resolve_cats_for_transformer(raw_type, title)
    if slug:
        return slug.replace("-", " ").title()
    if broad:
        return broad.title()
    return "Accessories"


def _valid_description_after_build(product: dict) -> bool:
    """Check the final description without wrapping generated HTML again."""
    return not _is_bad_description(_description_for_upload(product))


def _image_basename_key(url: str) -> str:
    """Match source and Shopify-hosted images by their stable filename."""
    name = urlparse((url or "").strip()).path.rsplit("/", 1)[-1].lower()
    stem, extension = os.path.splitext(name)
    if extension in {".jpg", ".jpeg", ".png", ".webp"}:
        return _UUID_SUFFIX_RE.sub("", stem)
    return name


def _variant_images_fit_upload_cap(product: dict) -> tuple[bool, list[str]]:
    """Ensure every declared variant image is included in the 10-image payload."""
    variants = product.get("variants") or []
    images = product.get("images") or []
    variant_image_urls = {
        str(v.get("variant_image") or "").strip()
        for v in variants
        if str(v.get("variant_image") or "").strip()
    }
    sorted_images = sorted(
        images,
        key=lambda img: (
            (img.get("src") or "").strip() not in variant_image_urls,
            img.get("position", 0),
        ),
    )
    uploaded_images = sorted_images[:10]
    unmatched = []
    for variant in variants:
        source_image = str(variant.get("variant_image") or "").strip()
        if not source_image:
            continue
        matches = [
            image for image in uploaded_images
            if _image_basename_key(str(image.get("src") or "")) == _image_basename_key(source_image)
        ]
        if len(matches) != 1:
            sku = str(variant.get("sku") or "(no SKU)")
            unmatched.append(sku)
    return not unmatched, unmatched


def validate_product(product: dict, existing_handles: set, existing_skus: set) -> tuple[bool, str]:
    """Hard-coded quality gate. Only products that pass all checks may be uploaded."""
    title = (product.get("title") or "").strip()
    if not title:
        return False, "empty title"
    if len(title) < 5:
        vendor = (product.get("vendor") or "").strip()
        if vendor:
            product["title"] = f"{vendor} {title}".strip()
            title = product["title"]
        if len(title) < 5:
            return False, "title too short"

    desc = (product.get("body_html") or "").strip()
    if _is_bad_description(desc) and not _valid_description_after_build(product):
        return False, "bad description"

    vendor = (product.get("vendor") or "").strip()
    if not vendor:
        # Derive vendor from first word of title if possible
        vendor = title.split()[0] if title.split() else ""
        product["vendor"] = vendor
    if not vendor:
        return False, "empty vendor"

    ptype = (product.get("product_type") or "").strip()
    if not ptype:
        product["product_type"] = _derive_product_type(title, ptype)
    if not product.get("product_type"):
        return False, "empty product type"

    sku = (product.get("sku") or "").strip()
    if not sku:
        return False, "empty SKU"
    if sku in existing_skus:
        return False, "duplicate SKU"

    h = (product.get("handle") or "").strip().lower()
    if not h:
        return False, "empty handle"
    if h in existing_handles or base_handle(h) in existing_handles:
        return False, "duplicate handle"

    images = product.get("images", [])
    if len(images) < 3:
        return False, f"only {len(images)} images (min 3)"

    variants = product.get("variants", [])
    if not variants:
        return False, "no variants"
    variant_images_ok, unmatched_variant_images = _variant_images_fit_upload_cap(product)
    if not variant_images_ok:
        return False, (
            "variant image mapping exceeds or misses the 10-image upload payload "
            f"({len(unmatched_variant_images)} unmatched SKU(s))"
        )

    quantities = []
    for variant in variants:
        try:
            qty = int(float(str(variant.get("inventory_qty") or "").strip()))
        except (TypeError, ValueError, OverflowError):
            continue
        if qty >= 0:
            quantities.append(qty)
    if len(quantities) == len(variants) and all(qty == 0 for qty in quantities):
        return False, "all source variants are out of stock"

    for v in variants:
        price = (v.get("price") or "").strip()
        if not price:
            return False, "missing variant price"
        try:
            if float(price) <= 0:
                return False, "invalid variant price"
        except ValueError:
            return False, "invalid variant price"

    return True, ""


def find_csv(scraper_id: str) -> str | None:
    for p in [
        f"scraped_files/{scraper_id}_latest.csv",
        f"exports/{scraper_id}_shopify.csv",
    ]:
        if os.path.exists(p):
            return p
    return None


def load_handle_filter(path: str) -> set[str]:
    """Read a CSV report's Handle column or a newline-separated handle list."""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Handle filter file not found: {path}")

    handles = set()
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        if path.lower().endswith(".csv"):
            reader = csv.DictReader(f)
            handle_column = next(
                (name for name in (reader.fieldnames or []) if name.strip().lower() == "handle"),
                None,
            )
            if not handle_column:
                raise ValueError(f"CSV handle filter has no Handle column: {path}")
            for row in reader:
                handle = (row.get(handle_column) or "").strip().lower()
                if handle:
                    handles.add(handle)
        else:
            handles = {line.strip().lower() for line in f if line.strip()}

    if not handles:
        raise ValueError(f"Handle filter file contains no handles: {path}")
    return handles


def state_path(scraper_id: str) -> str:
    suffix = "_test" if USE_TEST else ""
    return f"scraped_files/.upload_state_{scraper_id}{suffix}.json"


def load_state(scraper_id: str) -> set:
    path = state_path(scraper_id)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_state(scraper_id: str, handles: set):
    path = state_path(scraper_id)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(handles), f)


def _next_page_url(link_header: str) -> str | None:
    if not link_header:
        return None
    match = re.search(r'<([^>]+)>\s*;\s*rel="next"', link_header)
    return match.group(1) if match else None


def fetch_existing_products(scraper_id: str) -> list[dict]:
    """Fetch existing products with IDs, handles, and variant SKUs.

    SKU is the stable identity used to prevent a changed CSV handle from
    creating a second Shopify product.  Keep the product-level record here
    instead of reducing the pre-scan to two sets.
    """
    tag = f"rudrascrapper-{scraper_id}"
    # Some old uploads used the variant spelling "RudraScraper-*" (single r). Scan both
    # so we do not treat existing products as new and create duplicate handles.
    pre_scan_query = f"tag:{tag} OR tag:rudrascraper-{scraper_id}"
    products_out = []
    pages = 0
    cursor = None
    import time as _time
    start = _time.monotonic()
    while True:
        pages += 1
        query = {
            "query": f"""
            {{
              products(first: 250, after: {json.dumps(cursor) if cursor else "null"}, query: "{pre_scan_query}") {{
                edges {{
                  node {{
                    id
                    handle
                    variants(first: 100) {{
                      edges {{
                        node {{
                          sku
                        }}
                      }}
                    }}
                  }}
                  cursor
                }}
                pageInfo {{
                  hasNextPage
                }}
              }}
            }}
            """
        }
        for attempt in range(5):
            try:
                r = requests.post(GQL_URL, headers=HEADERS, json=query, timeout=60)
                r.raise_for_status()
                data = r.json()
                if data.get("errors"):
                    err = data["errors"][0].get("message", str(data["errors"]))
                    raise requests.exceptions.RequestException(f"GraphQL error: {err}")
                break
            except requests.exceptions.RequestException as e:
                if attempt < 4:
                    wait = 2 ** attempt
                    print(f"  ... pre-scan error {e}, retrying in {wait}s")
                    _time.sleep(wait)
                else:
                    raise
        products = data["data"]["products"]
        for edge in products.get("edges", []):
            n = edge["node"]
            products_out.append({
                "id": n.get("id", "").split("/")[-1],
                "handle": n.get("handle", "").strip().lower(),
                "skus": {
                    (v_edge["node"].get("sku") or "").strip()
                    for v_edge in n.get("variants", {}).get("edges", [])
                    if (v_edge["node"].get("sku") or "").strip()
                },
            })
        if not products.get("pageInfo", {}).get("hasNextPage"):
            break
        cursor = products["edges"][-1]["cursor"] if products.get("edges") else None
        if not cursor:
            break
        if pages % 10 == 0:
            elapsed = _time.monotonic() - start
            sku_count = len({s for p in products_out for s in p["skus"]})
            print(f"  ... pre-scan page {pages} | {len(products_out)} products | {sku_count} skus | {elapsed:.0f}s")
        _time.sleep(0.5)
    elapsed = _time.monotonic() - start
    sku_count = len({s for p in products_out for s in p["skus"]})
    print(f"  Fetched {len(products_out)} products, {sku_count} SKUs ({pages} pages) in {elapsed:.1f}s")
    return products_out


def fetch_existing_handles_skus(scraper_id: str) -> tuple[set, set]:
    """Backward-compatible set-only pre-scan for narrow helper scripts."""
    products = fetch_existing_products(scraper_id)
    handles = set()
    skus = set()
    for product in products:
        handle = product.get("handle", "")
        if handle:
            handles.add(handle)
            handles.add(base_handle(handle))
        skus.update(product.get("skus", set()))
    return handles, skus


def _canonical_image_url(url: str) -> str:
    """Treat Shopify CDN cache-query variants as the same image."""
    parsed = urlparse((url or "").strip())
    clean = parsed._replace(query="", fragment="").geturl()
    # BiRefNet's uploaded copy can carry a UUID suffix before the extension.
    return re.sub(
        r"_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?=\.[^./?]+$)",
        "",
        clean,
        flags=re.IGNORECASE,
    )


def load_csv_products(csv_path: str) -> list[dict]:
    # A few older exports contain Windows/Latin-1 punctuation despite being
    # labelled CSV. Replacement keeps the upload preflight alive; matching
    # fields such as Handle and SKU are ASCII in the affected exports.
    with open(csv_path, newline="", encoding="utf-8-sig", errors="replace") as f:
        rows = list(csv.DictReader(f))
    products_map = {}
    last_handle = None
    for row in rows:
        handle = (row.get("Handle") or "").strip().lower()
        if not handle:
            handle = last_handle
        if not handle:
            continue
        last_handle = handle
        if handle not in products_map:
            products_map[handle] = {
                "handle": handle,
                "title": (row.get("Title") or "").strip(),
                "body_html": (row.get("Body (HTML)") or "").strip(),
                "vendor": (row.get("Vendor") or "").strip(),
                "product_type": _infer_type_from_category((row.get("Type") or "").strip(), (row.get("Product Category") or "").strip()),
                "gender": _infer_gender_from_handle((row.get("Handle") or "").strip(), (row.get("Google Shopping / Gender") or "").strip().lower()),
                "age_group": (row.get("Google Shopping / Age Group") or "").strip().lower(),
                "product_category": (row.get("Product Category") or "").strip(),
                "tags": (row.get("Tags") or "").strip(),
                "variants": [],
                "images": [],
                "sku": None,
                "options": [],
                "currency": (row.get("currency") or "").strip().upper(),
            }
        # Capture option names once per product
        option_names = []
        for i in range(1, 4):
            name = (row.get(f"Option{i} Name") or "").strip()
            if name and name not in option_names:
                option_names.append(name)
        if option_names and not products_map[handle]["options"]:
            products_map[handle]["options"] = option_names
        sku = (row.get("Variant SKU") or "").strip()
        if not products_map[handle]["sku"] and sku:
            products_map[handle]["sku"] = sku

        # Extract images from every row first, because image-only rows have no SKU/price.
        img_src = (row.get("Image Src") or "").strip()
        img_pos = (row.get("Image Position") or "").strip()
        if img_src:
            existing = {_canonical_image_url(i.get("src")) for i in products_map[handle]["images"]}
            if _canonical_image_url(img_src) not in existing:
                img = {"src": img_src}
                if img_pos:
                    try: img["position"] = int(img_pos)
                    except: pass
                products_map[handle]["images"].append(img)
        all_imgs = (row.get("Variant All Images") or "").strip()
        if all_imgs:
            existing = {_canonical_image_url(i.get("src")) for i in products_map[handle]["images"]}
            for idx, url in enumerate(all_imgs.split("|"), start=len(products_map[handle]["images"]) + 1):
                url = url.strip()
                canonical = _canonical_image_url(url)
                if url and canonical not in existing:
                    existing.add(canonical)
                    products_map[handle]["images"].append({"src": url, "position": idx})

        # Also include the per-variant image so colour-specific images are in the gallery.
        variant_img = (row.get("Variant Image") or "").strip()
        if variant_img:
            existing = {_canonical_image_url(i.get("src")) for i in products_map[handle]["images"]}
            if _canonical_image_url(variant_img) not in existing:
                products_map[handle]["images"].append({"src": variant_img, "position": len(products_map[handle]["images"]) + 1})

        # Build variant only after image extraction so image-only rows still contribute images.
        currency = (row.get("currency") or products_map[handle]["currency"] or "").strip().upper()
        variant = {k: v for k, v in {
            "sku": sku,
            "price": _normalise_inr_price((row.get("Variant Price") or "").strip(), currency),
            "compare_at_price": _normalise_inr_price((row.get("Variant Compare At Price") or "").strip(), currency),
            "cost_per_item": (row.get("Cost per item") or "").strip(),
            "option1": (row.get("Option1 Value") or "").strip(),
            "option2": (row.get("Option2 Value") or "").strip(),
            "option3": (row.get("Option3 Value") or "").strip(),
            "grams": (row.get("Variant Grams") or "").strip(),
            "weight": (row.get("Variant Weight") or "").strip(),
            "weight_unit": (row.get("Variant Weight Unit") or "").strip(),
            "inventory_tracker": (row.get("Variant Inventory Tracker") or "").strip(),
            "inventory_qty": (row.get("Variant Inventory Qty") or "").strip(),
            "inventory_policy": (row.get("Variant Inventory Policy") or "").strip(),
            "variant_image": (row.get("Variant Image") or "").strip(),
        }.items() if v}
        # Skip empty placeholder rows that only carry images; a real variant must have SKU or price.
        if not variant.get("sku") and not variant.get("price"):
            continue
        products_map[handle]["variants"].append(variant)
    return list(products_map.values())


def find_aloyoga_option_split_groups(products: list[dict]) -> dict[str, list[str]]:
    """Find legacy Alo exports that split one option set into many product handles."""
    groups = {}
    for product in products:
        handle = (product.get("handle") or "").strip().lower()
        title = re.sub(r"\s+", " ", (product.get("title") or "").strip())
        variants = product.get("variants") or []
        if (
            not title
            or len(variants) != 1
            or not re.search(r"-options-\d+(?:-alo-yoga)?$", handle)
        ):
            continue

        key = title.casefold()
        group = groups.setdefault(key, {"title": title, "handles": []})
        group["handles"].append(handle)

    # A few duplicate-option splits can be legitimate; repeated groups of three
    # or more are treated as suspicious and require a refreshed export.
    return {
        group["title"]: sorted(group["handles"])
        for group in groups.values()
        if len(group["handles"]) >= 3
    }


def _infer_gender_from_handle(handle: str, csv_gender: str) -> str:
    """
    Infer gender from the CSV handle prefix (mens-/womens-) when the CSV gender
    field is empty. Unresolved products still default to women per project rule.
    """
    if csv_gender in ("male", "men", "mens"):
        return "men"
    if csv_gender in ("female", "women", "womens"):
        return "women"
    if csv_gender in ("unisex", "uni"):
        return "unisex"
    h = handle.lower().strip()
    if h.startswith("mens-") or "-mens-" in h:
        return "men"
    if h.startswith("womens-") or "-womens-" in h:
        return "women"
    return "women"


def _infer_type_from_category(csv_type: str, category: str) -> str:
    """Use the Shopify category (e.g. 'Sneakers in Shoes') when Type is empty."""
    if csv_type:
        return csv_type
    if category and " in " in category:
        return category.split(" in ", 1)[0].strip()
    return category.strip()


def _normalise_inr_price(price: str, currency: str) -> str:
    """
    Some Coach variants were written in paise (e.g. ₹5,371,782). Divide by 100
    when the value is unreasonably high for an INR retail price.
    """
    if not price or currency != "INR":
        return price
    try:
        p = float(price)
        if p > 2_500_000:
            return f"{p / 100:.2f}"
    except ValueError:
        pass
    return price


def merge_part_products(products: list) -> list:
    """
    Collapse CSV split products (handle-part-1, handle-part-2, ...) into a single
    base product only when the parts were split because of the 100-variant limit.
    If the parts were split because of a large price difference (median price ratio
    > 1.5), keep them as separate products so each storefront product has one
    consistent price per color. Keep oversized or option-colliding parts separate
    instead of truncating variants.
    """
    base_groups = {}
    for p in products:
        h = p.get("handle", "").strip().lower()
        if not h:
            continue
        if PART_RE.search(h):
            base = PART_RE.sub("", h)
            base_groups.setdefault(base, []).append(p)
        else:
            base_groups[h] = [p]

    merged = []
    for base, parts in base_groups.items():
        if len(parts) == 1:
            merged.append(parts[0])
            continue

        parts.sort(key=lambda p: _part_number(p.get("handle", "")) or 0)

        # Keep parts separate if merging would put two different prices under the
        # same color option. This is the real mixed-price bug we are trying to fix.
        color_prices = {}
        for part in parts:
            color_idx = None
            for idx, opt in enumerate(part.get("options", [])):
                opt_name = opt if isinstance(opt, str) else (opt.get("name") or "")
                if "color" in opt_name.lower():
                    color_idx = idx + 1  # option1, option2, ...
                    break
            for v in part.get("variants", []):
                color = v.get(f"option{color_idx}" if color_idx else "option1", "").strip()
                if not color:
                    continue
                try:
                    price = float(v.get("price", 0) or 0)
                except (ValueError, TypeError):
                    continue
                if price > 0:
                    color_prices.setdefault(color, set()).add(price)

        if any(len(prices) > 1 for prices in color_prices.values()):
            merged.extend(parts)
            continue

        combined_variants = [
            variant
            for part in parts
            for variant in part.get("variants", [])
        ]
        if len(combined_variants) > 100:
            merged.extend(parts)
            continue

        option_keys = set()
        has_duplicate_options = False
        for variant in combined_variants:
            key = tuple(
                str(variant.get(f"option{idx}") or "").strip().casefold()
                for idx in range(1, 4)
            )
            if key in option_keys:
                has_duplicate_options = True
                break
            option_keys.add(key)
        if has_duplicate_options:
            merged.extend(parts)
            continue

        # Variant-count split: merge back into the base handle.
        first = parts[0]
        first["handle"] = base
        title = first.get("title") or ""
        first["title"] = re.sub(r"\s*[—–-]\s*Part\s+\d+\s*$", "", title, flags=re.IGNORECASE).strip()

        seen_skus = {v.get("sku") for v in first["variants"] if v.get("sku")}
        seen_srcs = {i.get("src") for i in first["images"] if i.get("src")}
        for other in parts[1:]:
            for v in other.get("variants", []):
                sku = v.get("sku")
                if sku and sku not in seen_skus:
                    first["variants"].append(v)
                    seen_skus.add(sku)
            for i in other.get("images", []):
                src = i.get("src")
                if src and src not in seen_srcs:
                    first["images"].append(i)
                    seen_srcs.add(src)
            for opt in other.get("options", []):
                if opt not in first["options"]:
                    first["options"].append(opt)

        merged.append(first)
    return merged


def _part_number(handle: str) -> int:
    m = PART_RE.search(handle)
    if not m:
        return 0
    return int(m.group(0).rsplit("-", 1)[1])


def _infer_option_names(product: dict) -> list[dict]:
    """Return Shopify option-name dicts for a product, auto-inferring names from
    variant option values when the ``options`` list is blank.

    Shopify silently drops SKU / price / inventory tracking if a product is
    created with ``"options": []`` but its variants carry ``option1``/``option2``
    values.  This helper ensures we always send at least generic names so that
    the REST payload is valid.
    """
    names = product.get("options") or []
    if not names:
        # Derive from the first variant that has any option value set.
        first_v = next(
            (v for v in product.get("variants", []) if v.get("option1") or v.get("option2") or v.get("option3")),
            None,
        )
        if first_v:
            if first_v.get("option1"):
                names.append("Option 1")
            if first_v.get("option2"):
                names.append("Option 2")
            if first_v.get("option3"):
                names.append("Option 3")
    return [{"name": o} for o in names]


def build_payload(product: dict, scraper_id: str) -> dict:
    # Rebuild clean store tags from title/type/gender/vendor; the CSV may contain
    # raw source tags (e.g. Alo Yoga YGroup_/Filter:Size tags).
    gender = (product.get("gender") or "women").lower()
    if product.get("age_group") in {"kids", "kid", "children", "child"}:
        clean_tags = _build_kids_format_tags(
            product["title"], product["product_type"], product["vendor"]
        )
    else:
        clean_tags = _build_cruise_format_tags(
            product["title"], product["product_type"], gender, product["vendor"]
        )
    tags_set = set(t.strip() for t in clean_tags.split(",") if t.strip())
    tags_set.add(f"rudrascrapper-{scraper_id}")
    tags = ", ".join(sorted(tags_set))
    if product.get("age_group") in {"kids", "kid", "children", "child"}:
        gender = "UNISEX"
    elif "unisex" in tags_set:
        gender = "UNISEX"
    elif "men" in tags_set and "women" not in tags_set:
        gender = "MEN"
    else:
        gender = "WOMEN"
    brand = product["vendor"] or scraper_id.replace("_", " ").title()
    mirage_body = _description_for_upload({
        **product,
        "vendor": brand,
        "gender": gender,
    })
    # Cap images at 10 so product creation succeeds quickly on all stores.
    # Larger caps (e.g. 25) cause REST timeouts for image-heavy products.
    # Keep per-variant images first so the cap does not drop color-specific images.
    variant_image_urls = {v.get("variant_image", "").strip() for v in product.get("variants", []) if v.get("variant_image")}
    sorted_images = sorted(
        product["images"],
        key=lambda img: (img.get("src") not in variant_image_urls, img.get("position", 0)),
    )
    payload = {
        "product": {
            "title": product["title"] or product["handle"],
            "handle": product["handle"],
            "body_html": mirage_body or " ",
            "vendor": product["vendor"] or scraper_id.replace("_", " ").title(),
            "product_type": product["product_type"] or "",
            "tags": tags,
            "options": _infer_option_names(product),
            "variants": [],
            "images": sorted_images[:10],
        }
    }
    if product.get("product_category"):
        payload["product"]["category"] = product["product_category"]
    seen_variants = {}
    for v in product["variants"]:
        sku = v.get("sku", "").strip()
        if not sku:
            raise ValueError(
                f"{product.get('handle', 'product')}: variant is missing its SKU"
            )
        # Shopify rejects duplicate option combinations. Fail clearly rather
        # than silently creating a product with fewer variants than the CSV.
        opt_key = tuple(
            str(v.get(f"option{idx}") or "").strip().casefold()
            for idx in range(1, 4)
        )
        if opt_key in seen_variants:
            raise ValueError(
                f"{product.get('handle', 'product')}: duplicate option combination "
                f"{opt_key!r} for SKUs {seen_variants[opt_key]!r} and {sku!r}"
            )
        seen_variants[opt_key] = sku
        variant = {"sku": sku}
        if v.get("price"):
            variant["price"] = v["price"]
        if v.get("compare_at_price"):
            variant["compare_at_price"] = v["compare_at_price"]
        if v.get("option1"):
            variant["option1"] = v["option1"]
        if v.get("option2"):
            variant["option2"] = v["option2"]
        if v.get("option3"):
            variant["option3"] = v["option3"]
        if v.get("grams"):
            try: variant["grams"] = int(float(v["grams"]))
            except: pass
        if v.get("weight"):
            try: variant["weight"] = float(v["weight"])
            except: pass
        if v.get("weight_unit"):
            variant["weight_unit"] = v["weight_unit"]
        # Inventory tracking from CSV
        tracker = (v.get("inventory_tracker") or "").strip().lower()
        if tracker == "shopify":
            variant["inventory_management"] = "shopify"
        qty = v.get("inventory_qty", "")
        if qty:
            try:
                variant["inventory_quantity"] = int(float(qty))
            except:
                pass
        policy = (v.get("inventory_policy") or "").strip().lower()
        if policy in ("deny", "continue"):
            variant["inventory_policy"] = policy
        payload["product"]["variants"].append(variant)
    return payload


def create_product(product: dict, scraper_id: str) -> dict:
    payload = build_payload(product, scraper_id)
    max_retries = 3
    for attempt in range(max_retries):
        try:
            r = requests.post(
                f"{REST_BASE}/products.json",
                headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
                json=payload,
                timeout=120,
            )
            if r.status_code == 422:
                return {"ok": False, "skipped": True, "error": "Already exists (422)"}
            r.raise_for_status()
            prod = r.json().get("product", {})
            # Link each variant to its per-color image from the CSV.
            try:
                link_result = _link_variant_images(prod, product, scraper_id)
                if link_result["unmatched"]:
                    print(
                        f"  ⚠️ Variant image match missing for "
                        f"{len(link_result['unmatched'])} SKU(s): "
                        f"{', '.join(link_result['unmatched'][:5])}"
                    )
                    return _draft_after_variant_image_failure(
                        prod, "No unique uploaded image matched source variant image"
                    )
            except Exception as link_error:
                print(f"  ⚠️ Variant image linking failed: {link_error}")
                return _draft_after_variant_image_failure(prod, str(link_error))
            return {"ok": True, "id": prod.get("id"), "skipped": False}
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 422:
                return {"ok": False, "skipped": True, "error": "Already exists (422)"}
            if e.response is not None and e.response.status_code == 429 and attempt < max_retries - 1:
                retry_after = e.response.headers.get("Retry-After")
                try:
                    wait = float(retry_after) if retry_after else 2 ** attempt
                except ValueError:
                    wait = 2 ** attempt
                print(f"  ⏳ 429 throttled ({product.get('handle', '')[:30]}): retry after {wait:.0f}s")
                time.sleep(wait)
                continue
            if e.response is not None and 500 <= e.response.status_code < 600 and attempt < max_retries - 1:
                time.sleep(2 ** attempt)
                continue
            return {"ok": False, "skipped": False, "error": str(e)}
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if attempt < max_retries - 1:
                time.sleep(2 ** attempt)
                continue
            return {"ok": False, "skipped": False, "error": str(e)}
    return {"ok": False, "skipped": False, "error": "Max retries exceeded"}


def _draft_after_variant_image_failure(product: dict, reason: str) -> dict:
    """Keep a newly created product off the live storefront if image linking fails."""
    product_id = product.get("id")
    if not product_id:
        return {
            "ok": False, "skipped": False,
            "error": f"Variant image linking failed and product ID was unavailable: {reason}",
        }
    try:
        url = f"{REST_BASE}/products/{product_id}.json"
        for attempt in range(3):
            response = requests.put(
                url,
                headers=HEADERS,
                json={"product": {"id": product_id, "status": "draft"}},
                timeout=45,
            )
            if response.status_code == 429 and attempt < 2:
                try:
                    wait = float(response.headers.get("Retry-After", 2 ** attempt))
                except (TypeError, ValueError):
                    wait = 2 ** attempt
                time.sleep(max(wait, 1.0))
                continue
            response.raise_for_status()
            break
        return {
            "ok": False, "skipped": False, "created": True,
            "id": product_id, "error": f"Variant image linking failed; product set to draft: {reason}",
        }
    except Exception as draft_error:
        return {
            "ok": False, "skipped": False, "created": True,
            "id": product_id,
            "error": (
                f"Variant image linking failed ({reason}); draft fallback also failed "
                f"({draft_error})"
            ),
        }


def upload_scraper(scraper_id: str, dry_run: bool = False):
    csv_override = next(
        (arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--csv-file=")),
        None,
    )
    csv_path = os.path.expanduser(csv_override) if csv_override else find_csv(scraper_id)
    if not csv_path:
        print(f"❌ CSV not found for {scraper_id}")
        return 0, 0, 0
    if not os.path.isfile(csv_path):
        print(f"❌ CSV file not found: {csv_path}")
        return 0, 0, 0

    print(f"\n{'='*60}")
    print(f"[{scraper_id}] {'DRY RUN' if dry_run else 'UPLOAD'}")
    print(f"{'='*60}")

    products = load_csv_products(csv_path)
    products = merge_part_products(products)
    if scraper_id.strip().lower() == "aloyoga":
        split_groups = find_aloyoga_option_split_groups(products)
        if split_groups:
            split_count = sum(len(handles) for handles in split_groups.values())
            print(
                "❌ Refusing Alo Yoga upload: the CSV contains legacy "
                "single-variant option splits."
            )
            for title, handles in sorted(
                split_groups.items(), key=lambda item: len(item[1]), reverse=True
            ):
                print(
                    f"  {title}: {len(handles)} product handles "
                    f"(example: {handles[0]})"
                )
            print(
                "Regenerate the Alo Yoga CSV with the current scraper/transformer "
                "before uploading."
            )
            return 0, 0, split_count

    existing_products = fetch_existing_products(scraper_id)
    existing_handles = set()
    existing_skus = set()
    sku_to_products = {}
    handle_to_products = {}
    for existing in existing_products:
        live_handle = (existing.get("handle") or "").strip().lower()
        if live_handle:
            existing_handles.add(live_handle)
            existing_handles.add(base_handle(live_handle))
            handle_to_products.setdefault(live_handle, []).append(existing)
        for live_sku in existing.get("skus", set()):
            existing_skus.add(live_sku)
            sku_to_products.setdefault(live_sku.lower(), []).append(existing)
    if scraper_id.strip().lower() == "coach":
        products, excluded_products = filter_coach_products(products)
        print(
            f"Coach Restored/Reloved exclusion: skipped "
            f"{len(excluded_products)} source products permanently"
        )

    handles_file = next(
        (
            arg.split("=", 1)[1]
            for arg in sys.argv
            if arg.startswith("--handles-file=")
        ),
        None,
    )
    if handles_file:
        try:
            target_handles = load_handle_filter(handles_file)
        except (OSError, ValueError) as exc:
            print(f"❌ Invalid handle filter: {exc}")
            return 0, 0, 0

        available_handles = {p.get("handle", "").strip().lower() for p in products}
        missing_handles = target_handles - available_handles
        if missing_handles:
            print(
                f"❌ Handle filter contains {len(missing_handles)} handles "
                f"not found in {csv_path}; refusing partial upload."
            )
            for handle in sorted(missing_handles)[:10]:
                print(f"  - {handle}")
            return 0, 0, len(missing_handles)

        products = [
            p for p in products
            if p.get("handle", "").strip().lower() in target_handles
        ]
        print(f"Scoped to {len(products)} products from {handles_file}")

    state = load_state(scraper_id)
    # Part-product handles that were deleted from the store should not block re-upload.
    state.difference_update({h for h in state if PART_RE.search(h)})

    print(f"CSV: {len(products)} products | State: {len(state)} already uploaded")

    # Optional subset for testing
    upload_limit = None
    for arg in sys.argv:
        if arg.startswith("--limit="):
            try:
                upload_limit = int(arg.split("=", 1)[1])
            except ValueError:
                pass

    new_products = []
    rejected = {}
    handle_changes = []
    seen_handles = set()
    seen_skus = set()
    uploaded_handles = set(state)  # Needed early so duplicate-SKU/handle skips can be recorded
    for p in products:
        h = p["handle"]
        state_known = h in state
        sku = p.get("sku") or ""
        incoming_skus = {
            str(v.get("sku") or "").strip().lower()
            for v in p.get("variants", [])
            if str(v.get("sku") or "").strip()
        }
        if sku:
            incoming_skus.add(sku.lower())

        # SKU is the permanent product identity. If the scraper emits a new
        # handle for an existing live SKU, never create a second product.
        live_matches = {
            live["id"]: live
            for incoming_sku in incoming_skus
            for live in sku_to_products.get(incoming_sku, [])
        }
        if len(live_matches) == 1:
            live = next(iter(live_matches.values()))
            live_handle = live.get("handle", "")
            if live_handle and live_handle != h:
                handle_changes.append((p.get("title", h), h, live_handle, sku))
                print(
                    f"  ⚠️  Existing SKU matched; preserving live URL: "
                    f"{h} → {live_handle} (SKU {sku})"
                )
            # Record the live canonical handle, not the stale CSV handle.
            if live_handle:
                uploaded_handles.discard(h)
                uploaded_handles.add(live_handle)
            seen_handles.add(h)
            seen_skus.update(incoming_skus)
            continue
        if len(live_matches) > 1:
            reason = "SKU matches multiple live products — manual review required"
            rejected[reason] = rejected.get(reason, 0) + 1
            continue

        # A handle belonging to a different SKU is a collision, not a safe
        # duplicate. Stop it rather than letting Shopify create a suffixed URL.
        exact_handle_matches = handle_to_products.get(h, [])
        if exact_handle_matches:
            reason = "handle matches a different live SKU — manual review required"
            rejected[reason] = rejected.get(reason, 0) + 1
            print(f"  ⚠️  BLOCKED {p.get('title', h)}: {reason} ({h})")
            continue

        # State is only a resume hint. If the live pre-scan found no matching
        # SKU or handle, do not let a stale state entry create a product.
        if state_known:
            continue

        # Within-batch duplicate check so we never try to create the same product twice
        if h in seen_handles or sku in seen_skus:
            rejected["duplicate within CSV"] = rejected.get("duplicate within CSV", 0) + 1
            continue
        ok, reason = validate_product(p, existing_handles, existing_skus)
        if not ok:
            # A duplicate SKU or handle means the product is already on Shopify.
            # Treat it as already uploaded so it is skipped in future runs.
            if reason.startswith("duplicate SKU") or reason.startswith("duplicate handle"):
                uploaded_handles.add(h)
                seen_handles.add(h)
                seen_skus.add(sku)
                continue
            rejected[reason] = rejected.get(reason, 0) + 1
            # Record hard failures in the quality DB so they appear in the dashboard
            try:
                sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                from core.import_validator import validate_product as _qv, persist_validation as _qp
                _qr = _qv(p, scraper_id)
                _qp(_qr)
            except Exception:
                pass
            continue

        # Quality engine: full 5-dimension score (images, description, price, variants, inventory)
        # Only 100/100 products auto-publish; anything below goes to the review_queue table.
        _quality_passed = True
        try:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from core.import_validator import validate_product as _qv, persist_validation as _qp
            _qr = _qv(p, scraper_id)
            _qp(_qr)
            if not _qr.passed:
                q_reason = f"quality {_qr.total_score}/100 ({', '.join(_qr.all_issues[:2])})"
                rejected[q_reason[:80]] = rejected.get(q_reason[:80], 0) + 1
                _quality_passed = False
        except Exception as _qe:
            print(
                f"  ❌ Quality engine failed for {p.get('handle', '')}; "
                f"blocking upload: {_qe}"
            )
            _quality_passed = False

        if not _quality_passed:
            continue

        seen_handles.add(h)
        seen_skus.add(sku)
        new_products.append(p)

    if upload_limit:
        new_products = new_products[:upload_limit]
        print(f"Products to upload (limited to {upload_limit}): {len(new_products)}")
    else:
        print(f"Products to upload: {len(new_products)}")
    if rejected:
        print("Quality gate rejections:")
        for reason, count in sorted(rejected.items(), key=lambda x: -x[1]):
            print(f"  - {reason}: {count}")
    if handle_changes:
        print(f"Handle changes blocked by live SKU matching: {len(handle_changes)}")
    if not new_products:
        print("✅ Nothing new to upload")
        return 0, 0, 0

    if dry_run:
        for p in new_products[:5]:
            print(f"  - {p['title'][:50]}")
        if len(new_products) > 5:
            print(f"  ... and {len(new_products) - 5} more")
        print(f"⚠️  DRY RUN — {len(new_products)} would be uploaded")
        return len(new_products), 0, 0

    created = skipped = failed = 0
    uploaded_handles = set(state)
    start = time.monotonic()
    for i, p in enumerate(new_products):
        try:
            result = create_product(p, scraper_id)
            if result["ok"]:
                created += 1
                uploaded_handles.add(p["handle"])
                existing_skus.add(p.get("sku", ""))
                existing_handles.add(p["handle"])
                existing_handles.add(base_handle(p["handle"]))
                if created <= 3 or created % 25 == 0:
                    print(f"  ✅ {p['title'][:40]} (id={result.get('id')})")
            elif result.get("skipped"):
                skipped += 1
                # Do NOT add to state so genuine skips can be retried after the root cause is fixed
            else:
                failed += 1
                if failed <= 3:
                    print(f"  ❌ {p['title'][:40]}: {result['error'][:60]}")
        except Exception as e:
            failed += 1
            print(f"  ❌ {p['title'][:40]}: {e}")

        # Save state every 10 products
        if (i + 1) % 10 == 0:
            save_state(scraper_id, uploaded_handles)
            elapsed = time.monotonic() - start
            rate = (i + 1) / elapsed if elapsed > 0 else 0
            eta = (len(new_products) - i - 1) / rate if rate > 0 else 0
            print(f"  ... {i+1}/{len(new_products)} done ({created}c {skipped}s {failed}f) — {rate:.1f}/s ETA {eta/60:.0f}min")

        time.sleep(2.0)  # Rate limit (avoid 429 throttling on product create)

    save_state(scraper_id, uploaded_handles)
    print(f"Result: {created} created, {skipped} skipped, {failed} failed")
    return created, skipped, failed


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(
            "Usage: python scripts/fast_upload_one.py <scraper_id> "
            "[--live] [--test] [--csv-file=<path>] [--handles-file=<csv-or-list>]"
        )
        sys.exit(1)

    scraper_id = sys.argv[1]
    dry = "--live" not in sys.argv
    use_test = "--test" in sys.argv
    store_label = "TEST" if use_test else "MAIN"
    print(f"Target store: {store_label}")
    c, s, f = upload_scraper(scraper_id, dry_run=dry)
    print(f"\nTOTAL: {c} created, {s} skipped, {f} failed")
