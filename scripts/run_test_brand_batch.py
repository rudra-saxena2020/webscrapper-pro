#!/usr/bin/env python3
"""Refresh selected brand feeds and upload only fresh exports to Shopify TEST."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BRANDS = [
    ("gymshark", "scrapers.gymshark.gymshark", "complete_workflow_gymshark"),
    (
        "karllagerfeldparis",
        "scrapers.karl.karl",
        "complete_workflow_karllagerfeldparis",
    ),
    ("skims", "scrapers.skims.skims", "complete_workflow_skims"),
    ("youngla", "scrapers.youngla.youngla", "complete_workflow_youngla"),
    ("aloyoga", "scrapers.aloyoga.aloyoga", "complete_workflow_aloyoga"),
]
REPORT_PATH = Path("/tmp/test_brand_batch_report.json")


def _source_image_exporter(module):
    original = module.transform_to_shopify

    def transform(products, *args, **kwargs):
        kwargs["process_images"] = False
        return original(products, *args, **kwargs)

    module.transform_to_shopify = transform


def _validate_fresh_csv(
    scraper_id: str, started_at: float | None, max_age_seconds: int = 24 * 60 * 60
) -> tuple[Path, int]:
    path = ROOT / "scraped_files" / f"{scraper_id}_latest.csv"
    if not path.is_file():
        raise RuntimeError(f"{scraper_id} has no CSV export")
    file_mtime = path.stat().st_mtime
    if started_at is not None and file_mtime < started_at:
        raise RuntimeError(f"{scraper_id} did not produce a fresh CSV")
    if started_at is None and time.time() - file_mtime > max_age_seconds:
        raise RuntimeError(f"{scraper_id} CSV is older than 24 hours")
    with path.open(newline="", encoding="utf-8-sig") as source:
        rows = [
            row
            for row in csv.DictReader(source)
            if (row.get("Variant SKU") or "").strip()
            and (row.get("Variant Price") or "").strip()
        ]
    if not rows:
        raise RuntimeError(f"{scraper_id} produced no priced variants")
    return path, len(rows)


def _upload_test(scraper_id: str) -> str:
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
    total = ""
    assert process.stdout is not None
    for line in process.stdout:
        print(line, end="", flush=True)
        if line.startswith("TOTAL:"):
            total = line.strip()
    code = process.wait()
    if code != 0 or not total:
        raise RuntimeError(f"{scraper_id} TEST upload did not finish successfully")
    if total.endswith("failed") or " failed" in total:
        import re

        match = re.search(r"TOTAL:\s*\d+ created,\s*\d+ skipped,\s*(\d+) failed", total)
        if match and int(match.group(1)) > 0:
            raise RuntimeError(f"{scraper_id} TEST upload reported failures: {total}")
    return total


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--scrape-only",
        action="store_true",
        help="Refresh and validate source feeds without contacting Shopify",
    )
    modes.add_argument(
        "--upload-only",
        action="store_true",
        help="Upload only feeds refreshed within the last 24 hours",
    )
    parser.add_argument(
        "--brands",
        nargs="+",
        choices=[brand[0] for brand in BRANDS],
        help="Process only the selected brand IDs",
    )
    args = parser.parse_args(argv)
    os.chdir(ROOT)
    mode = "scrape" if args.scrape_only else "upload" if args.upload_only else "full"
    report_path = REPORT_PATH.with_name(f"test_brand_batch_{mode}_report.json")
    report = []
    for scraper_id, module_path, function_name in BRANDS:
        if args.brands and scraper_id not in args.brands:
            continue
        entry = {"brand": scraper_id, "status": "blocked"}
        print(f"\n=== {mode.title()} stage: {scraper_id} ===", flush=True)
        try:
            started_at = None
            result = None
            if not args.upload_only:
                from importlib import import_module

                module = import_module(module_path)
                _source_image_exporter(module)
                started_at = time.time()
                result = getattr(module, function_name)()
                if result == []:
                    raise RuntimeError("scraper returned no products")
            csv_path, variant_rows = _validate_fresh_csv(scraper_id, started_at)
            entry.update(
                status="fresh",
                source_products=(len(result) if isinstance(result, list) else None),
                variant_rows=variant_rows,
                csv_mtime=csv_path.stat().st_mtime,
            )
            if not args.scrape_only:
                total = _upload_test(scraper_id)
                entry.update(status="uploaded", result=total)
                print(f"RESULT {scraper_id}: {total}", flush=True)
            else:
                print(f"FRESH {scraper_id}: {variant_rows} priced variant rows", flush=True)
        except Exception as exc:
            entry["error"] = str(exc)[:500]
            print(f"BLOCKED {scraper_id}: {exc}", flush=True)
        report.append(entry)
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    expected_status = "fresh" if args.scrape_only else "uploaded"
    failures = [entry for entry in report if entry["status"] != expected_status]
    label = "fresh feeds" if args.scrape_only else "TEST uploads"
    print(
        f"\nBatch finished: {len(report) - len(failures)}/{len(report)} {label}.",
        flush=True,
    )
    print(f"Report: {report_path}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
