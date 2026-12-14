# backend/tests/formal_analysis.py
"""Fit, diagnose and compare the multilevel accuracy models.

Every expensive artefact is cached in ``folder`` and re-used on later runs:

* ``trace_<name>.nc``     posterior (fitted WITHOUT the log-likelihood group)
* ``loo_model<n>.pkl``    PSIS-LOO computed on a thinned copy of the posterior

Run from the repository root (the folder containing ``backend/``)::

    python -m backend.tests run                  # fit -> loo -> diagnostics -> compare
    python -m backend.tests fit --models 2 3
    python -m backend.tests loo --loo-draws 1000
    python -m backend.tests compare

Model
-----
Bernoulli-logit multilevel models written directly in PyMC (not bambi)::

    logit P(is_accurate) = Intercept + X @ beta + sum_g u_g[group_g]

* Fixed effects ``X`` (treatment coding, first level = reference): form_type,
  field_type, model, and ``form_page`` as a single NAR_2-vs-NAR_1 contrast.
  ``form_page`` is nested in ``form_type``, so full dummies for both are
  collinear (form_type_NAR == form_page_NAR_1 + form_page_NAR_2); the contrast
  spans the same model space with a full-rank design.
* Group effects sum to zero overall and within every level of the columns
  they are nested in (see ``PARENTS``: field within field_type;
  hospital_patient within hospital; page_field within field and within
  form_page)::

      u_g = B_g @ v_g,   v_g ~ N(0, sigma_g)

  where the columns of ``B_g`` are an orthonormal basis of the vectors meeting
  all those sum-to-zero constraints. This is ``pm.ZeroSumNormal`` generalised
  to nested groups: with a single parent each block is exactly zero-sum normal
  with marginal SD ``sigma_g * sqrt((n - 1) / n)`` for a parent with ``n`` levels.

  Why: with a free intercept and fixed effects, unconstrained effects leave
  directions such as "field_type[text] up, every text field down" or
  "hospital up, its patients down" identified only by the prior. NUTS explores
  those slowly (low ESS, R-hat > 1.01, tree depth near the maximum). The basis
  removes them without adding any parameter that only the prior informs (which
  would form a funnel with ``sigma_g``). The linear predictor and
  log-likelihood span the same space as the unconstrained model.

  A page_field whose field appears on a single page has an effect of exactly 0
  (the field effect already covers it). For the fields on two pages (always one
  ITF and one NAR page), ``page_field`` measures how much a field's ITF-vs-NAR
  difference departs from the average form/page difference, which the fixed
  effects already carry. Only the effects
  ``u_g`` (``1|<group>``), not ``v_g``, are reported in the diagnostics.
* Sampling uses NumPyro on the GPU via JAX (all chains vectorised on one
  device); ``--sampler pymc`` falls back to PyMC's CPU sampler.
"""

from __future__ import annotations

import os

# JAX pre-allocates 75 % of GPU memory by default; this model needs far less.
os.environ.setdefault("XLA_PYTHON_CLIENT_PREALLOCATE", "false")

import gc
import json
import pickle
import time
import warnings
from dataclasses import dataclass
from pathlib import Path

import arviz as az
import numpy as np
import pandas as pd
import xarray as xr

DEFAULT_FOLDER = Path(__file__).resolve().parent / "saved_models"
DATA_FILENAME = "mlm_eval_dataset.csv"
RESPONSE = "is_accurate"

FIXED_FACTORS = ["form_type", "field_type", "form_page", "model"]
FIXED = "is_accurate ~ form_type + field_type + form_page + model"


@dataclass(frozen=True)
class ModelSpec:
    number: int
    name: str                 # used in trace file names (trace_<name>.nc)
    groups: tuple[str, ...]   # random intercepts, one per grouping column

    @property
    def label(self) -> str:
        return f"Model {self.number}"

    @property
    def formula(self) -> str:
        return FIXED + "".join(f" + (1 | {g})" for g in self.groups)

    def trace_path(self, folder: Path) -> Path:
        return folder / f"trace_{self.name}.nc"

    def loo_path(self, folder: Path) -> Path:
        return folder / f"loo_model{self.number}.pkl"

    def diagnostics_path(self, folder: Path) -> Path:
        return folder / f"diagnostics_model{self.number}.json"


MODELS: dict[int, ModelSpec] = {
    1: ModelSpec(1, "one", ("hospital",)),
    2: ModelSpec(2, "two", ("hospital", "field")),
    3: ModelSpec(3, "three", ("hospital", "hospital_patient", "field")),
    4: ModelSpec(4, "four", ("hospital", "hospital_patient", "field", "page_field")),
}

# Each group's effects sum to zero overall and within each level of these
# columns. Every listed column must be a function of the group (nesting).
PARENTS: dict[str, tuple[str, ...]] = {
    "hospital": (),
    "field": ("field_type",),
    "hospital_patient": ("hospital",),
    "page_field": ("field", "form_page"),
}

# Groups sampled centred (v ~ N(0, sigma)); any others are non-centred
# (v = sigma * z, z ~ N(0, 1)). Centred suits groups whose levels are each
# backed by many rows (here >= ~70 per patient and ~80k per hospital), where
# non-centred offsets become strongly correlated with sigma.
CENTRED = {"hospital", "field", "hospital_patient", "page_field"}

# Sequential comparisons: (newer, older)
PAIRS = [(2, 1), (3, 2), (4, 3)]


@dataclass
class FitConfig:
    draws: int = 2000
    tune: int = 2000
    chains: int = 4
    cores: int = 4
    random_seed: int = 42
    target_accept: float = 0.9
    sampler: str = "numpyro"    # "numpyro" (JAX, GPU if available) or "pymc" (CPU)


# --------------------------------------------------------------------------- #
# Data / design
# --------------------------------------------------------------------------- #
def load_data(folder: Path, data_path: Path | None = None) -> pd.DataFrame:
    return pd.read_csv(data_path or folder / DATA_FILENAME)


def fixed_design(data: pd.DataFrame) -> pd.DataFrame:
    """Full-rank treatment-coded fixed-effects matrix (no intercept column)."""
    X = pd.get_dummies(data[FIXED_FACTORS].astype("category"), drop_first=True,
                       prefix_sep="[", dtype=float)
    X.columns = [f"{c}]" for c in X.columns]
    # form_page is nested in form_type: keep only the within-NAR contrast.
    nested = [c for c in X.columns if c.startswith("form_page[")]
    keep = [c for c in nested if c.endswith("_2]")]
    X = X.drop(columns=[c for c in nested if c not in keep])
    if np.linalg.matrix_rank(X.assign(_1=1.0).to_numpy()) != X.shape[1] + 1:
        raise ValueError(f"fixed-effects design is rank deficient: {list(X.columns)}")
    return X


def group_index(data: pd.DataFrame, group: str,
                levels: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Integer codes for ``group`` (against ``levels`` if given) and the levels."""
    cat = pd.Categorical(data[group], categories=levels)
    if (cat.codes < 0).any():
        raise ValueError(f"data contain {group} levels that the model has not seen")
    return cat.codes.astype(np.int64), np.asarray(cat.categories)


def zero_sum_basis(data: pd.DataFrame, group: str, levels: np.ndarray) -> np.ndarray:
    """Orthonormal basis (levels x k) of vectors summing to 0 overall and within
    each level of every column in ``PARENTS[group]``.

    With one parent this is a block-diagonal Helmert basis: a parent with ``n``
    levels contributes ``n - 1`` columns, a parent with one level none.
    """
    from scipy.linalg import null_space

    constraints = [np.ones((len(levels), 1))]
    for parent in PARENTS[group]:
        pairs = data[[group, parent]].drop_duplicates()
        if pairs[group].duplicated().any():
            raise ValueError(f"{group} is not nested in {parent}")
        parent_of = pairs.set_index(group)[parent].reindex(levels)
        constraints.append(pd.get_dummies(parent_of).to_numpy(float))
    B = null_space(np.hstack(constraints).T)
    if B.shape[1] == 0:
        raise ValueError(f"{group}: the constraints leave no free effects")
    return B


def build_model(spec: ModelSpec, data: pd.DataFrame):
    import pymc as pm  # heavy import, only when a model is actually needed

    X = fixed_design(data)
    idx, coords = {}, {"fixed": list(X.columns)}
    for g in spec.groups:
        idx[g], coords[g] = group_index(data, g)

    with pm.Model(coords=coords) as model:
        intercept = pm.Normal("Intercept", 0.0, 2.5)
        beta = pm.Normal("beta", 0.0, 1.5, dims="fixed")
        eta = intercept + pm.math.dot(X.to_numpy(), beta)
        for g in spec.groups:
            B = zero_sum_basis(data, g, coords[g])
            model.add_coord(f"{g}__zerosum", np.arange(B.shape[1]))
            sigma = pm.HalfNormal(f"1|{g}_sigma", 1.0)
            if g in CENTRED:
                v = pm.Normal(f"1|{g}_raw", 0.0, sigma, dims=f"{g}__zerosum")
            else:
                v = sigma * pm.Normal(f"1|{g}_offset", 0.0, 1.0, dims=f"{g}__zerosum")
            u = pm.Deterministic(f"1|{g}", pm.math.dot(B, v), dims=g)
            eta = eta + u[idx[g]]
        pm.Bernoulli(RESPONSE, logit_p=eta, observed=data[RESPONSE].to_numpy())
    return model


def _atomic_pickle(obj, path: Path) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as f:
        pickle.dump(obj, f)
    os.replace(tmp, path)


def _atomic_netcdf(idata: az.InferenceData, path: Path) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    idata.to_netcdf(str(tmp))
    os.replace(tmp, path)


def thin_factor(idata: az.InferenceData, target_draws: int) -> int:
    total = idata.posterior.sizes["chain"] * idata.posterior.sizes["draw"]
    return max(1, total // target_draws)


# --------------------------------------------------------------------------- #
# Stages
# --------------------------------------------------------------------------- #
def get_trace(spec: ModelSpec, folder: Path, data: pd.DataFrame | None,
              cfg: FitConfig, refit: bool = False) -> az.InferenceData:
    """Load ``trace_<name>.nc`` if it exists, otherwise fit and save it.

    The trace is opened lazily (arviz default), so nothing large is read into
    memory until it is sliced/used.
    """
    path = spec.trace_path(folder)
    if path.exists() and not refit:
        print(f"[{spec.label}] loading {path.name}", flush=True)
        return az.from_netcdf(str(path))

    if data is None:
        raise ValueError("data is required to fit a model")
    import pymc as pm

    print(f"[{spec.label}] fitting ({cfg.sampler}): {spec.formula}", flush=True)
    model = build_model(spec, data)
    kwargs = {}
    if cfg.sampler == "numpyro":
        kwargs = {"nuts_sampler": "numpyro",
                  "nuts_sampler_kwargs": {"chain_method": "vectorized"}}
    else:
        kwargs = {"cores": cfg.cores}
    start = time.perf_counter()
    with model:
        # No log-likelihood here: for all draws it is far too large. It is
        # computed later on a thinned copy (see get_loo).
        idata = pm.sample(
            draws=cfg.draws,
            tune=cfg.tune,
            chains=cfg.chains,
            random_seed=cfg.random_seed,
            target_accept=cfg.target_accept,
            idata_kwargs={"log_likelihood": False},
            **kwargs,
        )
    elapsed = time.perf_counter() - start
    idata.posterior.attrs["sampling_seconds"] = elapsed
    idata.posterior.attrs["sampler"] = cfg.sampler
    _atomic_netcdf(idata, path)
    print(f"[{spec.label}] sampled in {elapsed / 60:.1f} min; trace saved -> {path.name}",
          flush=True)
    return idata


def _reff(posterior) -> float:
    """Relative ESS used by PSIS, computed exactly as ``az.loo`` does by default."""
    n_samples = posterior.sizes["chain"] * posterior.sizes["draw"]
    if posterior.sizes["chain"] == 1:
        return 1.0
    ess_p = az.ess(posterior, method="mean")
    return float(np.hstack([ess_p[v].values.ravel() for v in ess_p.data_vars]).mean()
                 / n_samples)


def _combine_loo_chunks(parts: list):
    """Merge pointwise ``az.loo`` results computed on disjoint observation chunks.

    PSIS-LOO is computed independently for each observation, so the pointwise
    values of the chunks are exactly those of a single full-data call; only the
    totals (elpd, SE, p_loo) need to be recombined.
    """
    loo_i = xr.concat([p.loo_i for p in parts], dim="__obs__")
    pareto_k = xr.concat([p.pareto_k for p in parts], dim="__obs__")
    n = loo_i.size
    first = parts[0]
    out = first.copy()
    out["elpd_loo"] = float(loo_i.values.sum())
    out["se"] = float((n * np.var(loo_i.values)) ** 0.5)
    out["p_loo"] = float(sum(p.p_loo for p in parts))
    out["n_data_points"] = n
    out["warning"] = bool(np.any(pareto_k.values > first.good_k))
    out["loo_i"] = loo_i.assign_coords(__obs__=np.arange(n))
    out["pareto_k"] = pareto_k.assign_coords(__obs__=np.arange(n))
    return out


class _LogLik:
    """Pointwise Bernoulli-logit log-likelihood from posterior draws, by chunk.

    Group levels and fixed-effect columns are taken from the posterior's coords,
    so data are always aligned with the parameters they were fitted with.
    """

    def __init__(self, spec: ModelSpec, posterior: xr.Dataset, data: pd.DataFrame):
        self.shape = (posterior.sizes["chain"], posterior.sizes["draw"])
        s = self.shape[0] * self.shape[1]
        X = fixed_design(data)
        cols = list(posterior["beta"].coords["fixed"].values)
        if list(X.columns) != cols:
            raise ValueError(f"design columns {list(X.columns)} != posterior {cols}")
        self.X = X.to_numpy()
        self.y = data[RESPONSE].to_numpy().astype(bool)
        self.intercept = posterior["Intercept"].values.reshape(s, 1)
        self.beta = posterior["beta"].values.reshape(s, -1)
        self.effects = []
        for g in spec.groups:
            u = posterior[f"1|{g}"]
            idx, _ = group_index(data, g, levels=u.coords[g].values)
            self.effects.append((u.values.reshape(s, -1), idx))

    def __call__(self, start: int, stop: int) -> xr.Dataset:
        eta = self.intercept + self.beta @ self.X[start:stop].T
        for u, idx in self.effects:
            eta += u[:, idx[start:stop]]
        # log sigmoid(eta) if y else log sigmoid(-eta), computed stably
        ll = -np.logaddexp(0.0, np.where(self.y[start:stop], -eta, eta))
        ll = ll.reshape(*self.shape, stop - start)
        return xr.Dataset({RESPONSE: (("chain", "draw", "__obs__"), ll)})


def get_loo(spec: ModelSpec, folder: Path, data: pd.DataFrame | None,
            cfg: FitConfig, loo_draws: int = 2000, recompute: bool = False,
            refit: bool = False, chunk_size: int = 25_000):
    """Load ``loo_model<n>.pkl`` or compute LOO on a ~``loo_draws`` thinned copy.

    The log-likelihood is never materialised for all observations at once
    (draws x 561k obs is ~9 GB per float64 array). It is computed and
    PSIS-smoothed ``chunk_size`` observations at a time and the pointwise
    results are combined.
    """
    path = spec.loo_path(folder)
    if path.exists() and not (recompute or refit):
        with open(path, "rb") as f:
            return pickle.load(f)

    if data is None:
        raise ValueError("data is required to compute the log-likelihood")
    idata = get_trace(spec, folder, data, cfg, refit=refit)
    thin = thin_factor(idata, loo_draws)
    posterior = idata.posterior.sel(draw=slice(None, None, thin)).load()
    n_kept = posterior.sizes["chain"] * posterior.sizes["draw"]
    reff = _reff(reported_posterior(posterior))
    loglik = _LogLik(spec, posterior, data)

    n_obs = len(data)
    n_chunks = -(-n_obs // chunk_size)
    print(f"[{spec.label}] LOO: {n_kept} draws (thin={thin}), "
          f"{n_obs:,} obs in {n_chunks} chunks of {chunk_size:,}", flush=True)

    parts = []
    with warnings.catch_warnings():
        # The Pareto-k warning is re-evaluated on the combined result.
        warnings.filterwarnings("ignore", message="Estimated shape parameter of Pareto")
        for i, start in enumerate(range(0, n_obs, chunk_size), 1):
            ll = loglik(start, min(start + chunk_size, n_obs))
            parts.append(az.loo(az.InferenceData(log_likelihood=ll),
                                pointwise=True, reff=reff))
            del ll
            if i % 5 == 0 or i == n_chunks:
                print(f"[{spec.label}]   chunk {i}/{n_chunks} done", flush=True)

    loo = _combine_loo_chunks(parts)
    if loo.warning:
        print(f"[{spec.label}] WARNING: max Pareto k = {float(loo.pareto_k.max()):.2f} "
              f"> {loo.good_k:.2f}", flush=True)
    _atomic_pickle(loo, path)
    print(f"[{spec.label}] LOO saved -> {path.name}", flush=True)

    del parts, posterior, loglik, idata
    gc.collect()
    return loo


def reported_posterior(posterior: xr.Dataset) -> xr.Dataset:
    """Posterior without sampler coordinates (``_offset``/``_raw``) and constants.

    Group effects that are fixed at 0 by the centring (a page_field whose field
    appears on one page) have no variance, so R-hat/ESS are undefined for them.
    """
    keep = [v for v in posterior.data_vars
            if not v.endswith(("_offset", "_raw"))]
    post = posterior[keep]
    for v in keep:
        dims = [d for d in post[v].dims if d not in ("chain", "draw")]
        if dims:
            varying = post[v].std(("chain", "draw")) > 0
            post = post.drop_sel({dims[0]: post[v][dims[0]].values[~varying.values]})
    return post


def get_diagnostics(spec: ModelSpec, folder: Path, data: pd.DataFrame | None,
                    cfg: FitConfig, loo=None, recompute: bool = False) -> dict:
    """R-hat / ESS / divergences / tree depth (+ max Pareto k when LOO is available)."""
    path = spec.diagnostics_path(folder)
    if path.exists() and not recompute:
        diag = json.loads(path.read_text())
    else:
        idata = get_trace(spec, folder, data, cfg)
        post = az.InferenceData(posterior=reported_posterior(idata.posterior))
        rhat = az.rhat(post)
        ess_b = az.ess(post, method="bulk")
        ess_t = az.ess(post, method="tail")
        stats = idata.sample_stats
        diag = {
            "max_rhat": max(float(rhat[v].max()) for v in rhat.data_vars),
            "min_ess_bulk": min(float(ess_b[v].min()) for v in ess_b.data_vars),
            "min_ess_tail": min(float(ess_t[v].min()) for v in ess_t.data_vars),
            "divergences": int(stats["diverging"].sum()),
        }
        if "tree_depth" in stats:
            diag["mean_tree_depth"] = float(stats["tree_depth"].mean())
        if "sampling_seconds" in idata.posterior.attrs:
            diag["sampling_minutes"] = float(idata.posterior.attrs["sampling_seconds"]) / 60
        del idata, post
        gc.collect()

    if loo is not None:
        diag["max_pareto_k"] = float(loo.pareto_k.max())
    path.write_text(json.dumps(diag, indent=2))

    extra = "".join([
        f"; mean tree depth = {diag['mean_tree_depth']:.1f}" if "mean_tree_depth" in diag else "",
        f"; sampling = {diag['sampling_minutes']:.1f} min" if "sampling_minutes" in diag else "",
        f"; max Pareto k = {diag['max_pareto_k']:.2f}" if "max_pareto_k" in diag else "",
    ])
    print(f"[{spec.label}] max R-hat = {diag['max_rhat']:.3f}; "
          f"min bulk ESS = {diag['min_ess_bulk']:.0f}; "
          f"min tail ESS = {diag['min_ess_tail']:.0f}; "
          f"divergences = {diag['divergences']}{extra}", flush=True)
    return diag


def compare_sequential(loos: dict[int, object],
                       pairs: list[tuple[int, int]] = PAIRS) -> pd.DataFrame:
    rows = []
    for new, old in pairs:
        if new not in loos or old not in loos:
            continue
        a, b = MODELS[new].label, MODELS[old].label
        c = az.compare({a: loos[new], b: loos[old]}, ic="loo")
        dse = c["dse"].iloc[1]                                 # SE of the pairwise difference
        delta = loos[new].elpd_loo - loos[old].elpd_loo        # positive = new model better
        rows.append({
            "Comparison": f"{a} vs {b}",
            "ΔELPD": delta,
            "SE(Δ)": dse,
            "ΔELPD / SE": delta / dse,
            "Δp_LOO": loos[new].p_loo - loos[old].p_loo,
        })
    return pd.DataFrame(rows)


def format_comparison(seq: pd.DataFrame) -> str:
    if seq.empty:
        return "No comparable model pairs (need LOO for both models of a pair)."
    out = seq.assign(**{
        "ΔELPD (SE)": seq.apply(lambda r: f"{r['ΔELPD']:,.1f} ({r['SE(Δ)']:,.1f})", axis=1),
        "ΔELPD / SE": seq["ΔELPD / SE"].round(1),
        "Δp_LOO": seq["Δp_LOO"].round(1),
    })[["Comparison", "ΔELPD (SE)", "ΔELPD / SE", "Δp_LOO"]]
    return out.to_markdown(index=False)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def _needs_data(specs, folder: Path, stages: set[str], refit: bool, recompute_loo: bool) -> bool:
    for s in specs:
        if refit or not s.trace_path(folder).exists():
            if "fit" in stages or "loo" in stages:
                return True
        if "loo" in stages and (recompute_loo or not s.loo_path(folder).exists()):
            return True    # needed to compute the log-likelihood
    return False


def run(models: list[int], stages: set[str], folder: Path = DEFAULT_FOLDER,
        data_path: Path | None = None, cfg: FitConfig | None = None,
        loo_draws: int = 2000, refit: bool = False, recompute_loo: bool = False,
        loo_chunk_size: int = 25_000) -> None:
    cfg = cfg or FitConfig()
    folder.mkdir(parents=True, exist_ok=True)
    specs = [MODELS[m] for m in models]

    data = (load_data(folder, data_path)
            if _needs_data(specs, folder, stages, refit, recompute_loo) else None)

    loos = {}
    for spec in specs:
        if "fit" in stages:
            get_trace(spec, folder, data, cfg, refit=refit)
            gc.collect()
        if "loo" in stages:
            loos[spec.number] = get_loo(spec, folder, data, cfg, loo_draws,
                                        recompute=recompute_loo or refit,
                                        refit=refit and "fit" not in stages,
                                        chunk_size=loo_chunk_size)
        if "diagnostics" in stages:
            get_diagnostics(spec, folder, data, cfg, loo=loos.get(spec.number),
                            recompute=refit or recompute_loo)

    if "compare" in stages:
        # Pull any cached LOO results not computed in this run.
        for spec in specs:
            if spec.number not in loos and spec.loo_path(folder).exists():
                with open(spec.loo_path(folder), "rb") as f:
                    loos[spec.number] = pickle.load(f)
        print(format_comparison(compare_sequential(loos)), flush=True)
