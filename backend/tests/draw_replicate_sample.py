# backend/tests/draw_replicate_sample.py

"""
Draw the page sample for the repeatability analysis (repeat runs at one
temperature, `bulk_upload --temperature T --replicate K --file-list ...`).

The sample has two parts, flagged separately so the analysis can weight
them correctly:

  random_sample   n pages drawn at random, stratified by form page
                  (ITF_1, NAR_1, NAR_2) x hospital with proportional
                  allocation: estimates run-to-run variability for a
                  typical page.
  failed_at_t0    EVERY page that failed (nothing extracted) in the
                  original T=0 run: answers whether those failures recur
                  or a retry rescues them. Too rare (<1%) to appear in a
                  random sample of a few hundred pages.

Population: pages with a gold-standard annotation that were processed in
the original T=0 run (in llm_metrics_t000.json, written by
`extract_key_structure.py --temperatures 0 ...`).

Writes <out>.csv (image_filename, form_type, page, hospital, stratum,
random_sample, failed_at_t0) and <out>.txt (one file name per line, for
--file-list).

Usage:
    python draw_replicate_sample.py                       # n=400, seed 42
    python draw_replicate_sample.py --n 600 --seed 7 --out replicate_sample_600
"""

import json
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent


def page_population(gold_csv: Path, metrics_json: Path) -> pd.DataFrame:
    """One row per gold-annotated page processed at T=0, with its T=0 status."""
    gold = pd.read_csv(gold_csv, usecols=["hospital", "patient_id", "form_type", "page"])
    pages = gold.drop_duplicates(["patient_id", "form_type", "page"]).copy()
    pages["image_filename"] = (
        pages["form_type"] + "_" + pages["patient_id"].astype(str)
        + "_page_" + pages["page"].astype(str) + ".png"
    )
    metrics = json.load(open(metrics_json, encoding="utf-8"))
    pages = pages[pages["image_filename"].isin(metrics.keys())].copy()
    pages["failed_at_t0"] = pages["image_filename"].map(
        lambda name: metrics[name].get("status") != "success"
    )
    pages["stratum"] = pages["form_type"] + "_" + pages["page"].astype(str) + "|H" + pages["hospital"].astype(str)
    return pages.reset_index(drop=True)


def stratified_sample(pages: pd.DataFrame, n: int, seed: int) -> pd.Index:
    """n pages, allocated to strata in proportion to their size (largest
    remainder, so the total is exactly n), then drawn at random within each."""
    sizes = pages["stratum"].value_counts().sort_index()
    quota = sizes / sizes.sum() * n
    alloc = np.floor(quota).astype(int)
    shortfall = n - alloc.sum()
    alloc[(quota - alloc).sort_values(ascending=False).index[:shortfall]] += 1
    rng = np.random.default_rng(seed)
    chosen = []
    for stratum, k in alloc.items():
        members = pages.index[pages["stratum"] == stratum].to_numpy()
        chosen.extend(rng.choice(members, size=min(k, len(members)), replace=False))
    return pd.Index(sorted(chosen))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--n", type=int, default=400, help="Random pages to draw (default 400)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed (default 42)")
    parser.add_argument("--gold", default="gold_standard_dataset.csv")
    parser.add_argument("--metrics", default="llm_metrics_t000.json",
                        help="Metrics of the original T=0 run (default llm_metrics_t000.json)")
    parser.add_argument("--no-failed", action="store_true",
                        help="Do not add the pages that failed at T=0")
    parser.add_argument("--out", default="replicate_sample", help="Output prefix (.csv and .txt)")
    args = parser.parse_args()

    pages = page_population(SCRIPT_DIR / args.gold, SCRIPT_DIR / args.metrics)
    if args.n > len(pages):
        raise SystemExit(f"--n {args.n} exceeds the {len(pages)} pages available")

    pages["random_sample"] = False
    pages.loc[stratified_sample(pages, args.n, args.seed), "random_sample"] = True
    keep = pages["random_sample"] | (pages["failed_at_t0"] & (not args.no_failed))
    sample = pages[keep].sort_values(["form_type", "page", "hospital", "patient_id"])

    columns = ["image_filename", "form_type", "page", "hospital", "stratum", "random_sample", "failed_at_t0"]
    sample[columns].to_csv(SCRIPT_DIR / f"{args.out}.csv", index=False)
    (SCRIPT_DIR / f"{args.out}.txt").write_text("\n".join(sample["image_filename"]) + "\n", encoding="utf-8")

    print(f"Population: {len(pages):,} gold pages processed at T=0 "
          f"({int(pages['failed_at_t0'].sum())} failed)")
    print(f"Sample: {len(sample)} pages = {int(sample['random_sample'].sum())} random "
          f"+ {int((sample['failed_at_t0'] & ~sample['random_sample']).sum())} extra failed-at-T=0 "
          f"({int((sample['failed_at_t0'] & sample['random_sample']).sum())} failed pages were drawn at random)")
    summary = sample.groupby(["form_type", "page"]).agg(
        pages=("image_filename", "size"),
        random=("random_sample", "sum"),
        failed_at_t0=("failed_at_t0", "sum"),
        hospitals=("hospital", "nunique"),
    )
    print(summary.to_string())
    print(f"Wrote {args.out}.csv and {args.out}.txt")


if __name__ == "__main__":
    main()
