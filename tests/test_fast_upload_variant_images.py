import importlib
import sys


def _load_uploader(monkeypatch):
    monkeypatch.setenv("MAIN_SHOPIFY_STORE_URL", "example.myshopify.com")
    monkeypatch.setenv("MAIN_SHOPIFY_ACCESS_TOKEN", "test-token")
    sys.modules.pop("scripts.fast_upload_one", None)
    return importlib.import_module("scripts.fast_upload_one")


def test_variant_image_link_uses_rehosted_filename_and_existing_image(monkeypatch):
    uploader = _load_uploader(monkeypatch)
    monkeypatch.setattr(uploader, "REST_BASE", "https://unit.test/admin/api")
    assert uploader._image_basename_key("https://brand.example/red.png?v=1") == "red"
    assert uploader._image_basename_key("https://brand.example/red.webp") == "red"
    assert uploader._image_basename_key("https://cdn.shopify.com/files/red.jpg?v=3") == "red"
    assert (
        uploader._image_basename_key(
            "https://cdn.shopify.com/files/P00696992_56635cb1-8e05-4939-be79-80fd5bac4fbc.jpg"
        )
        == "p00696992"
    )
    calls = []

    class Response:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

    def fake_put(url, **kwargs):
        calls.append((url, kwargs))
        return Response()

    monkeypatch.setattr(uploader.requests, "put", fake_put)
    result = uploader._link_variant_images(
        {
            "id": 42,
            "images": [{"id": 900, "src": "https://cdn.shopify.com/files/red.jpg?v=3"}],
            "variants": [{"id": 101, "sku": "SKU-RED"}],
        },
        {"variants": [{
            "sku": "SKU-RED",
            "variant_image": "https://brand.example/red.jpg?width=1200",
        }]},
    )

    assert result == {"linked": 1, "unmatched": []}
    assert calls[0][0] == "https://unit.test/admin/api/products/42/images/900.json"
    assert calls[0][1]["json"] == {
        "image": {"id": 900, "variant_ids": [101]}
    }


def test_variant_image_link_skips_ambiguous_or_unmatched_images(monkeypatch):
    uploader = _load_uploader(monkeypatch)
    monkeypatch.setattr(uploader, "REST_BASE", "https://unit.test/admin/api")
    calls = []
    monkeypatch.setattr(uploader.requests, "put", lambda *args, **kwargs: calls.append(args))

    result = uploader._link_variant_images(
        {
            "id": 42,
            "images": [
                {"id": 900, "src": "https://cdn.shopify.com/files/red.jpg"},
                {"id": 901, "src": "https://cdn.shopify.com/files/red.jpg"},
            ],
            "variants": [{"id": 101, "sku": "SKU-RED"}],
        },
        {"variants": [{
            "sku": "SKU-RED",
            "variant_image": "https://brand.example/red.jpg",
        }]},
    )

    assert result == {"linked": 0, "unmatched": ["SKU-RED"]}
    assert calls == []


def test_aloyoga_link_uses_only_a_unique_existing_image_for_same_color(monkeypatch):
    uploader = _load_uploader(monkeypatch)
    monkeypatch.setattr(uploader, "REST_BASE", "https://unit.test/admin/api")
    monkeypatch.setattr(uploader.time, "sleep", lambda _seconds: None)

    class Response:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

    calls = []
    monkeypatch.setattr(
        uploader.requests,
        "put",
        lambda url, **kwargs: (calls.append((url, kwargs)) or Response()),
    )

    product = {
        "id": 42,
        "images": [{
            "id": 900,
            "src": "https://cdn.shopify.com/files/A0051U_01_b1_a2.jpg",
        }],
        "variants": [{"id": 101, "sku": "A0051U011S"}],
    }
    csv_product = {"variants": [{
        "sku": "A0051U011S",
        "variant_image": "https://brand.example/A0051U_01_b1_a1.jpg",
    }]}

    result = uploader._link_variant_images(product, csv_product, "aloyoga")
    assert result == {"linked": 1, "unmatched": []}
    assert calls[0][1]["json"]["image"]["id"] == 900

    other_brand = uploader._link_variant_images(product, csv_product, "other")
    assert other_brand == {"linked": 0, "unmatched": ["A0051U011S"]}


def test_new_product_is_set_to_draft_when_variant_linking_fails(monkeypatch):
    uploader = _load_uploader(monkeypatch)

    class CreateResponse:
        status_code = 201

        def raise_for_status(self):
            return None

        def json(self):
            return {"product": {"id": 42}}

    class DraftResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

    draft_calls = []
    monkeypatch.setattr(uploader.requests, "post", lambda *args, **kwargs: CreateResponse())
    monkeypatch.setattr(
        uploader, "_link_variant_images",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("API rejected image link")),
    )
    monkeypatch.setattr(
        uploader.requests, "put",
        lambda url, **kwargs: (draft_calls.append((url, kwargs)) or DraftResponse()),
    )

    result = uploader.create_product({
        "title": "Red jacket",
        "handle": "red-jacket",
        "vendor": "Example",
        "product_type": "Jackets",
        "gender": "women",
        "tags": "",
        "body_html": "A jacket description long enough to be valid.",
        "images": [{"src": "https://cdn.example/red.jpg", "position": 1}],
        "variants": [{
            "sku": "SKU-RED",
            "price": "1000",
            "option1": "Red",
            "variant_image": "https://cdn.example/red.jpg",
        }],
    }, "example")

    assert result["ok"] is False
    assert result["created"] is True
    assert "set to draft" in result["error"]
    assert draft_calls[0][1]["json"] == {
        "product": {"id": 42, "status": "draft"}
    }


def test_uploader_rejects_fully_source_oos_products(monkeypatch):
    uploader = _load_uploader(monkeypatch)
    product = {
        "title": "Red jacket",
        "vendor": "Example",
        "body_html": "A valid jacket description.",
        "handle": "red-jacket",
        "sku": "SKU-RED",
        "images": [
            {"src": f"https://cdn.example/{name}.jpg"}
            for name in ("front", "back", "side")
        ],
        "variants": [{
            "sku": "SKU-RED",
            "price": "1000",
            "inventory_qty": "0",
        }],
    }
    assert uploader.validate_product(product, set(), set()) == (
        False, "all source variants are out of stock"
    )

    product["variants"][0]["inventory_qty"] = "2"
    assert uploader.validate_product(product, set(), set()) == (True, "")


def test_uploader_rejects_variant_images_omitted_by_ten_image_cap(monkeypatch):
    uploader = _load_uploader(monkeypatch)
    images = [
        {"src": f"https://cdn.example/color-{index}.jpg", "position": index + 1}
        for index in range(11)
    ]
    variants = [
        {
            "sku": f"SKU-{index}",
            "price": "1000",
            "variant_image": f"https://brand.example/color-{index}.jpg",
        }
        for index in range(11)
    ]
    product = {
        "title": "Colorful jacket",
        "vendor": "Example",
        "product_type": "Jackets",
        "body_html": "A valid jacket description.",
        "handle": "colorful-jacket",
        "sku": "SKU-0",
        "images": images,
        "variants": variants,
    }

    ok, reason = uploader.validate_product(product, set(), set())

    assert not ok
    assert "10-image upload payload" in reason
