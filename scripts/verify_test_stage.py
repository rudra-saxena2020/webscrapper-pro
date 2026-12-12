#!/usr/bin/env python3
"""Read-only verification of the eight-brand Shopify Test staging task."""

import importlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BRANDS = [
    "aloyoga",
    "cruise_fashion_kids",
    "gymshark",
    "hoka",
    "karllagerfeldparis",
    "mytheresa_kids",
    "skims",
    "youngla",
]

# Counts observed before this staging task began.
MAIN_BASELINE = {
    "aloyoga": 19,
    "cruise_fashion_kids": 0,
    "gymshark": 12,
    "hoka": 0,
    "karllagerfeldparis": 0,
    "mytheresa_kids": 0,
    "skims": 0,
    "youngla": 70,
}

PRODUCTS_QUERY = """
query Products($cursor: String, $search: String!) {
  products(first: 250, after: $cursor, query: $search) {
    edges {
      cursor
      node { id handle status }
    }
    pageInfo { hasNextPage }
  }
}
"""


def _load_uploader(test_store: bool):
    previous_argv = sys.argv
    sys.argv = ["fast_upload_one.py"] + (["--test"] if test_store else [])
    sys.modules.pop("scripts.fast_upload_one", None)
    try:
        return importlib.import_module("scripts.fast_upload_one")
    finally:
        sys.argv = previous_argv


def _products_for_brand(uploader, scraper_id: str) -> list[dict]:
    tag_searches = (
        f"tag:rudrascrapper-{scraper_id}",
        f"tag:rudrascraper-{scraper_id}",
    )
    products_by_id = {}
    for status in ("active", "draft", "archived"):
        for tag_search in tag_searches:
            cursor = None
            status_search = f"{tag_search} status:{status}"
            while True:
                response = uploader.requests.post(
                    uploader.GQL_URL,
                    headers=uploader.HEADERS,
                    json={
                        "query": PRODUCTS_QUERY,
                        "variables": {"cursor": cursor, "search": status_search},
                    },
                    timeout=60,
                )
                response.raise_for_status()
                payload = response.json()
                if payload.get("errors"):
                    raise RuntimeError(
                        f"Shopify query failed for {scraper_id}: "
                        f"{payload['errors'][0].get('message', 'unknown GraphQL error')}"
                    )
                connection = payload["data"]["products"]
                edges = connection["edges"]
                products_by_id.update(
                    (edge["node"]["id"], edge["node"]) for edge in edges
                )
                if not connection["pageInfo"]["hasNextPage"]:
                    break
                cursor = edges[-1]["cursor"]
                time.sleep(0.25)
    return list(products_by_id.values())


def _summarize(products: list[dict]) -> dict:
    statuses = {"ACTIVE": 0, "DRAFT": 0, "ARCHIVED": 0}
    for product in products:
        status = str(product.get("status") or "").upper()
        statuses[status] = statuses.get(status, 0) + 1
    return {"products": len(products), "states": statuses}


def main() -> int:
    test_uploader = _load_uploader(test_store=True)
    main_uploader = _load_uploader(test_store=False)
    report = {"test": {}, "main": {}, "main_matches_baseline": True}

    for scraper_id in BRANDS:
        test_summary = _summarize(_products_for_brand(test_uploader, scraper_id))
        main_summary = _summarize(_products_for_brand(main_uploader, scraper_id))
        report["test"][scraper_id] = test_summary
        report["main"][scraper_id] = main_summary
        if main_summary["products"] != MAIN_BASELINE[scraper_id]:
            report["main_matches_baseline"] = False

    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["main_matches_baseline"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
