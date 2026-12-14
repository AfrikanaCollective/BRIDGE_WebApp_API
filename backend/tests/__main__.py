# backend/tests/__main__.py
"""CLI entry point: ``python -m backend.tests <command> [options]``.

Commands (each re-uses cached artefacts in --folder):
  run          fit -> loo -> diagnostics -> compare  (default)
  fit          fit models / load existing trace_<name>.nc
  loo          compute LOO on a thinned posterior / load loo_model<n>.pkl
  diagnostics  R-hat, ESS, divergences, max Pareto k
  compare      sequential LOO comparison table
"""

import argparse
from pathlib import Path

from .formal_analysis import DEFAULT_FOLDER, MODELS, FitConfig, run

STAGES = {
    "run": {"fit", "loo", "diagnostics", "compare"},
    "fit": {"fit"},
    "loo": {"loo"},
    "diagnostics": {"loo", "diagnostics"},
    "compare": {"loo", "compare"},
}


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="python -m backend.tests",
                                description="Formal multilevel-model analysis")
    p.add_argument("command", nargs="?", default="run", choices=STAGES)
    p.add_argument("--models", type=int, nargs="+", default=sorted(MODELS),
                   choices=sorted(MODELS), help="model numbers (default: all)")
    p.add_argument("--folder", type=Path, default=DEFAULT_FOLDER,
                   help=f"cache folder for traces / LOO (default: {DEFAULT_FOLDER})")
    p.add_argument("--data", type=Path, default=None,
                   help="CSV dataset (default: <folder>/mlm_eval_dataset.csv)")
    p.add_argument("--loo-draws", type=int, default=2000,
                   help="approx. total posterior draws used for log-likelihood/LOO")
    p.add_argument("--loo-chunk-size", type=int, default=25_000,
                   help="observations per log-likelihood/LOO chunk (lower = less RAM)")
    p.add_argument("--refit", action="store_true", help="ignore existing traces and refit")
    p.add_argument("--recompute-loo", action="store_true", help="ignore cached LOO results")
    p.add_argument("--draws", type=int, default=2000)
    p.add_argument("--tune", type=int, default=2000)
    p.add_argument("--chains", type=int, default=4)
    p.add_argument("--cores", type=int, default=4)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--target-accept", type=float, default=0.9)
    p.add_argument("--sampler", choices=["numpyro", "pymc"], default="numpyro",
                   help="numpyro: JAX/GPU, chains vectorised (default); pymc: CPU")
    a = p.parse_args(argv)

    cfg = FitConfig(draws=a.draws, tune=a.tune, chains=a.chains, cores=a.cores,
                    random_seed=a.seed, target_accept=a.target_accept, sampler=a.sampler)
    run(models=a.models, stages=STAGES[a.command], folder=a.folder, data_path=a.data,
        cfg=cfg, loo_draws=a.loo_draws, refit=a.refit, recompute_loo=a.recompute_loo,
        loo_chunk_size=a.loo_chunk_size)


if __name__ == "__main__":
    main()
