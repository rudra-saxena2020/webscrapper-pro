#!/usr/bin/env python3
"""Refresh kids feeds and upload only fresh exports to TEST."""

import argparse
import csv
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scrapers.cruise_fashion import cruise_fashion as cruise_module  # noqa: E402
from scrapers.mytheresa import mytheresa as mytheresa_module  # noqa: E402


def _use_source_images(products, *args, **kwargs):
    """Keep trusted source image URLs and skip optional CPU-heavy cutouts."""
    from core.shopify_transformer import transform_to_shopify

    kwargs["process_images"] = False
    return transform_to_shopify(products, *args, **kwargs)


cruise_module.transform_to_shopify = _use_source_images
mytheresa_module.transform_to_shopify = _use_source_images


JOBS = [
    ("mytheresa_kids", mytheresa_module.complete_workflow_mytheresa_kids),
    ("cruise_fashion_kids", cruise_module.complete_workflow_cruise_fashion_kids),
]


def validate_fresh_export(
    scraper_id: str,
    started_at: float | None,
    max_age_seconds: int = 24 * 60 * 60,
) -> Path:
    csv_path = ROOT / "scraped_files" / f"{scraper_id}_latest.csv"
    if not csv_path.is_file():
        raise RuntimeError(f"{scraper_id} did not create a CSV export")
    file_mtime = csv_path.stat().st_mtime
    if started_at is not None and file_mtime < started_at:
        raise RuntimeError(f"{scraper_id} did not create a fresh CSV export")
    if started_at is None and time.time() - file_mtime > max_age_seconds:
        raise RuntimeError(f"{scraper_id} CSV is older than 24 hours")
    if csv_path.stat().st_size == 0:
        raise RuntimeError(f"{scraper_id} produced an empty CSV export")

    with csv_path.open(newline="", encoding="utf-8-sig") as source:
        valid_rows = [
            row for row in csv.DictReader(source)
            if (row.get("Variant SKU") or "").strip()
            and (row.get("Variant Price") or "").strip()
        ]
    if not valid_rows:
        raise RuntimeError(f"{scraper_id} export has no priced product variants")
    print(f"{scraper_id}: validated {len(valid_rows)} priced variant rows", flush=True)
    return csv_path


def upload_test(scraper_id: str) -> None:
    command = [
        sys.executable,
        "-u",
        str(ROOT / "scripts" / "fast_upload_one.py"),
        scraper_id,
        "--test",
        "--live",
    ]
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    total_line = ""
    assert process.stdout is not None
    for line in process.stdout:
        print(line, end="", flush=True)
        if line.startswith("TOTAL:"):
            total_line = line.strip()
    return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(f"{scraper_id} TEST upload exited with status {return_code}")

    match = re.search(r"TOTAL:\s*(\d+) created,\s*(\d+) skipped,\s*(\d+) failed", total_line)
    if not match:
        raise RuntimeError(f"{scraper_id} TEST upload did not report a final result")
    if int(match.group(3)) > 0:
        raise RuntimeError(f"{scraper_id} TEST upload reported failed products: {total_line}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only",
        choices=[scraper_id for scraper_id, _scraper in JOBS],
        help="Process only one kids brand",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--scrape-only",
        action="store_true",
        help="Refresh and validate a source feed without contacting Shopify",
    )
    modes.add_argument(
        "--upload-only",
        action="store_true",
        help="Upload a fresh export without running the source scraper",
    )
    args = parser.parse_args(argv)

    os.chdir(ROOT)
    failures = []
    jobs = [
        (scraper_id, scraper)
        for scraper_id, scraper in JOBS
        if not args.only or scraper_id == args.only
    ]
    for scraper_id, scraper in jobs:
        stage = (
            "Source refresh"
            if args.scrape_only
            else "TEST upload from fresh export"
            if args.upload_only
            else "Scrape and TEST upload"
        )
        print(f"\n=== {stage}: {scraper_id} ===", flush=True)
        try:
            if args.upload_only:
                result = True
                started_at = None
            else:
                started_at = time.time()
                result = scraper()
            if result == []:
                raise RuntimeError(f"{scraper_id} scrape returned no products")
            validate_fresh_export(scraper_id, started_at)
            if not args.scrape_only:
                upload_test(scraper_id)
        except Exception as exc:
            print(f"ERROR {scraper_id}: {exc}", flush=True)
            failures.append(scraper_id)

    if failures:
        print(f"\nKids TEST run completed with failures: {', '.join(failures)}", flush=True)
        return 1
    print("\nSelected kids stage completed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())