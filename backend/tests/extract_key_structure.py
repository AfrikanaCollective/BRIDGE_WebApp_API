# backend/tests/extract_key_structure.py

"""
Connects to MongoDB and extracts the unique nested key structure of the
`cleaned_json` field, grouped by (form_type, page_number), across all
documents where status == 'success'.

For each group, keys from every matching document's cleaned_json are unioned
together while preserving the original nested structure. A level of the
structure whose children are all plain (non-dict) values is collapsed into a
sorted list of key names, matching the example format in the request. A
level that contains at least one nested dict is kept as a dict, so nested
substructures aren't flattened away.

Also exports one JSON file covering every document in the collection: each
entry is keyed by the document's `image_filename`, with the value being its
`cleaned_json` flattened down to a single level of leaf key:value pairs
(section/grouping structure discarded).

Also exports per-page timing and token metrics (LLM/agent processing time,
gateway latency, prompt/completion tokens, done_reason, model that answered)
keyed by `image_filename`, for every document regardless of status.

Usage:
    python extract_key_structure.py
    python extract_key_structure.py --db mydb --collection mycoll --output result.json
    python extract_key_structure.py --audit   # audit DB -> *_audit.json outputs
    python extract_key_structure.py --reprocess           # production, post-processing re-run
    python extract_key_structure.py --audit --reprocess   # audit, post-processing re-run

    # Audit export for temperature-sweep runs (T>0), same format as --audit:
    python extract_key_structure.py --temperature 0.5          # -> *_audit_t050.json
    python extract_key_structure.py --temperature 0.25 0.5 1   # several
    python extract_key_structure.py --temperature all          # T=0 + every <audit_db>_tNNN

    # Temperature-sweep error analysis (after `bulk_upload --temperature T` runs):
    python -m tests.extract_key_structure --temperatures 0 0.25 0.5 0.75 1.0

    # Repeatability (after `bulk_upload --temperature 0 --replicate K` runs):
    python -m tests.extract_key_structure --temperatures 0 --replicates 1 2 3 4 5 \
        --file-list tests/replicate_sample.txt   # every run: the sampled pages only

    python -m tests.extract_key_structure --temperatures 0 --replicates 1 2 3 4 5 --file-list tests/replicate_sample.txt

--temperatures reads one database per temperature (T=0 from the existing
audit run by default, see --t0-source), re-runs the current post-processing
on every stored raw_json, and writes per temperature llm_dataset_tNNN.json
(cleaned), llm_dataset_raw_tNNN.json (raw) and llm_metrics_tNNN.json, plus
llm_dataset_temperatures.json linking each field to its raw and cleaned value
at every temperature. See export_temperature_datasets().

--reprocess re-runs the CURRENT post-model processing (form agents) on each
record's stored raw model output (`raw_json`) instead of using the stored
`cleaned_json`/`coverage`/`completeness`. Use it on both databases so the two
models' results are compared through identical post-processing code. It is
read-only: nothing is written back to MongoDB or MinIO. Outputs get a
`_reprocessed` suffix.
"""

import json
import asyncio
import logging
import argparse
from pathlib import Path
from typing import Any, Dict
from collections import defaultdict
from pymongo import MongoClient
from config.settings import settings

SCRIPT_DIR = Path(__file__).resolve().parent

def merge_keys(existing, new_value):
    """
    Recursively merge the key structure of `new_value` (a value taken from a
    document's cleaned_json) into `existing` (the structure accumulated so
    far for that key/level across previously processed documents).

    Behavior:
      - If new_value is a dict, `existing` becomes/stays a dict mapping each
        key to its recursively merged substructure.
      - If new_value is a leaf (anything that isn't a dict), and `existing`
        isn't already known to be a dict (from another document), `existing`
        becomes a leaf marker (None).
      - If a key is a dict in one document but a plain value in another, the
        dict form wins — nested structure is never discarded once seen,
        since we only care about key shape, not the actual values.
    """
    if isinstance(new_value, dict):
        if not isinstance(existing, dict):
            existing = {}
        for k, v in new_value.items():
            existing[k] = merge_keys(existing.get(k), v)
        return existing
    else:
        if isinstance(existing, dict):
            return existing
        return None  # leaf marker


def structure_to_output(node):
    """
    Convert the internal merged structure (dicts + None leaf markers) into
    the requested output shape:

      - A dict whose values are ALL leaf markers (None) becomes a sorted
        list of its key names — this matches the example in the request,
        e.g. mother_details -> ["mother's_age_in_years", "total_number_of_pregnancies", ...]
      - A dict containing at least one nested dict value is kept as a dict:
        nested keys recurse into their own converted substructure, and any
        leaf keys at that same level are represented with a null value so
        they aren't silently dropped.
    """
    if not isinstance(node, dict):
        return None

    if all(v is None for v in node.values()):
        return sorted(node.keys())

    output = {}
    for k, v in node.items():
        if isinstance(v, dict):
            output[k] = structure_to_output(v)
        else:
            output[k] = None
    return output


def flatten_cleaned_json(value: Dict[str, Any]) -> Dict[str, Any]:
    """
    Recursively flatten a nested cleaned_json dict down to its leaf
    key:value pairs, discarding section/grouping structure. If the same
    leaf key appears under more than one branch, the last one encountered
    wins.
    """
    flat: Dict[str, Any] = {}

    def _recurse(node: Dict[str, Any]) -> None:
        for key, val in node.items():
            if isinstance(val, dict):
                _recurse(val)
            else:
                flat[key] = val

    _recurse(value)
    return flat


DOCUMENT_PROJECTION = {
    "_id": 0,
    "image_filename": 1,
    "form_type": 1,
    "page_number": 1,
    "status": 1,
    "model": 1,
    "metrics": 1,
    "cleaned_json": 1,
    "coverage": 1,
    "completeness": 1,
    "raw_json": 1,
    "processing_time_llm_seconds": 1,
    "processing_time_agent_seconds": 1,
}


async def _reprocess_documents(docs):
    """Re-run post-model processing on each doc's stored raw_json, in place.

    Feeds the agent exactly what the live pipeline feeds it
    (FormProcessor._process_with_agent on the stored raw model output), and
    derives status with the same rule as StorageService (coverage 0 -> failed).
    """
    from services.form_processor import FormProcessor

    # Agents log a warning per unconvertible field; thousands of docs would
    # bury the progress output.
    for name in ("agents", "services.form_processor"):
        logging.getLogger(name).setLevel(logging.ERROR)

    processor = FormProcessor(storage_service=object())  # storage is never used here
    failed = 0
    for i, doc in enumerate(docs, 1):
        raw = doc.get("raw_json")
        if not raw or not doc.get("image_filename") or not doc.get("form_type"):
            failed += 1
            continue
        _, cleaned_json, _, coverage, completeness = await processor._process_with_agent(
            raw,
            Path(doc["image_filename"]),
            form_type=doc["form_type"],
            page_number=doc.get("page_number"),
        )
        doc["cleaned_json"] = cleaned_json
        doc["coverage"] = coverage
        doc["completeness"] = completeness
        doc["status"] = "failed" if coverage == 0.0 else "success"
        if i % 500 == 0:
            print(f"   ...reprocessed {i}/{len(docs)}")
    print(f"Reprocessed {len(docs) - failed}/{len(docs)} document(s) "
          f"({failed} without raw_json/form_type kept as stored)")


# ==================== Temperature-sweep error analysis ====================
# Gateway sampling defaults, i.e. what every record without an echoed
# metrics.sampling (the existing audit / production runs) was decoded with.
GATEWAY_DEFAULT_SAMPLING = {"temperature": 0.0, "top_k": 1, "top_p": 1.0, "seed": 42}


def _temperature_key(temperature: float) -> str:
    """JSON key for a temperature: 0.0 -> '0', 0.25 -> '0.25', 1.0 -> '1'."""
    return f"{temperature:g}"


def _agent_input_markdown(raw_json: Any) -> str:
    """Rebuild exactly the markdown FormProcessor._process_with_agent feeds the
    agent from a stored raw_json (a JSON string of the parsed model output)."""
    try:
        parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    except json.JSONDecodeError:
        parsed = {"response": raw_json}
    if isinstance(parsed, dict):
        return "\n```json\n" + json.dumps(parsed, indent=2) + "\n```\n"
    return f"\n{raw_json}\n"


def _schema_key_map(agent) -> Dict[str, str]:
    """key_token(schema key) -> canonical cleaned key. Same mapping as
    BaseAgent._normalize_field_names."""
    mapping: Dict[str, str] = {}
    for schema_key, field_def in agent._get_all_schema_fields().items():
        desc = field_def.get("description", "")
        canon = agent._key_token(desc) if desc else agent._key_token(schema_key)
        mapping[agent._key_token(schema_key)] = canon
    return mapping


def _verbatim_raw_values(agent, content: str) -> Dict[str, Any]:
    """Model output values, verbatim, keyed by canonical cleaned key.

    Runs only the agent's key/structure steps (JSON extraction, structure
    normalisation, flattening, ticked-option expansion, section-prefix key
    repair) and none of the value-changing ones (unit stripping, option-key
    collapsing, parity split, N/A skipping, type conversion, NAR page-2
    mass-positive diagnosis filter). Fields the model only expressed through
    several keys (e.g. "Fever Y"/"Fever N", "Parity" -> live/dead) are absent
    here; callers fall back to the agent's normalized_data for those.
    """
    # The NAR mass-positive filter nullifies values: a cleaning step, not raw.
    if hasattr(agent, "_filter_diagnosis_false_positives"):
        agent._filter_diagnosis_false_positives = lambda data: data

    form_data = agent._extract_json_from_markdown(content)
    if form_data:
        form_data = agent._normalize_json_structure(form_data)
    if not form_data:
        form_data = agent._parse_text_form_data(content)
    if not form_data:
        return {}
    form_data = agent._flatten_nested_json(form_data)
    form_data = agent._expand_ticked_option_keys(form_data)
    form_data = agent._fix_prefixed_keys(form_data)

    key_map = _schema_key_map(agent)
    raw: Dict[str, Any] = {}
    for key, value in form_data.items():
        canon = key_map.get(agent._key_token(key))
        if canon and canon not in raw:
            raw[canon] = value
    return raw


async def _analyse_document(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Re-run the current post-model processing on one stored record and
    return its raw and cleaned values keyed by canonical field name."""
    import tempfile
    from services.form_processor import FormProcessor

    image_filename = doc["image_filename"]
    form_type = doc["form_type"]
    page_number = (
        doc.get("page_number")
        or FormProcessor.extract_page_number(Path(image_filename))
        or 1
    )
    agent_class = FormProcessor.get_agent_for_form_type(form_type)
    content = _agent_input_markdown(doc.get("raw_json"))

    # Full agent pipeline, invoked as FormProcessor._process_with_agent does.
    agent = agent_class(page_number)
    with tempfile.TemporaryDirectory() as tmp:
        md_path = Path(tmp) / f"{form_type.lower()}_{Path(image_filename).stem}.md"
        md_path.write_text(content, encoding="utf-8")
        for method in ("process_itf_file", "process_nar_file", "process_file"):
            if hasattr(agent, method):
                result = await getattr(agent, method)(str(md_path))
                break

    ok = result.get("status") == "success"
    cleaned_sections = (
        (result.get("sections") or result.get("data") or result.get("cleaned_data") or {})
        if ok else {}
    )
    coverage = result.get("coverage") if ok else None
    normalized = (result.get("normalized_data") or {}) if ok else {}
    verbatim = _verbatim_raw_values(agent_class(page_number), content)

    return {
        "page_number": page_number,
        "status": "failed" if not ok or coverage == 0.0 else "success",
        "coverage": coverage,
        "completeness": result.get("completeness") if ok else None,
        "cleaned": flatten_cleaned_json(cleaned_sections) if isinstance(cleaned_sections, dict) else {},
        "normalized": normalized,
        "verbatim": verbatim,
    }


def _json_safe(value: Any) -> Any:
    """Agents may produce dates/sets etc.; keep the export JSON-serialisable."""
    try:
        json.dumps(value)
        return value
    except TypeError:
        return str(value)


def export_temperature_datasets(args) -> None:
    """Build the temperature-sweep error-analysis datasets.

    For each temperature, reads its MongoDB database (read-only), re-runs the
    current agents on every stored raw_json, and writes:

      llm_dataset_<tag>.json      {image_filename: {field: cleaned value}}
                                  (success pages; same shape as llm_dataset.json)
      llm_dataset_raw_<tag>.json  {image_filename: {field: raw value}}
      llm_metrics_<tag>.json      per-page timing/token metrics + sampling

    and one combined file (--temperature-output) linking every field to its
    values at every temperature:

      {"temperatures": {"0.5": {db, sampling, pages, ...}},
       "pages":  {image_filename: {form_type, page_number,
                                   runs: {"0.5": {status, coverage, completeness}}}},
       "fields": {image_filename: {field: {"0.5": {raw, raw_derived, cleaned}}}}}

    raw is the model's verbatim value; for fields the model only expressed
    across several keys, it is the agent's pre-type-conversion value and
    raw_derived is true. cleaned is the final cleaned_json value (None when
    the field was dropped, e.g. "N/A").
    """
    for name in ("agents", "services.form_processor"):
        logging.getLogger(name).setLevel(logging.ERROR)

    temperatures = sorted(set(args.temperatures))
    replicates = sorted(set(args.replicates or [1]))
    client = MongoClient(settings.get_mongodb_uri())

    combined: Dict[str, Any] = {"temperatures": {}, "pages": {}, "fields": {}}

    # One run per (temperature, repeat). Repeat 1 is the original run; repeat
    # K >= 2 is bulk_upload --replicate K. With --replicates EVERY run is
    # keyed/tagged "<T>_rKK", repeat 1 included ("t000_r01"): repeat 1 is
    # re-processed with the current agent code, and must not overwrite the
    # temperature-sweep files (llm_dataset_t000.json) an analysis was run on.
    # --file-list: read only these pages from every run (the repeat runs only
    # hold the page sample; the original run holds every page).
    page_filter: Dict[str, Any] = {}
    if args.file_list:
        names = sorted({
            Path(line.strip()).name
            for line in Path(args.file_list).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        })
        if not names:
            raise SystemExit(f"--file-list {args.file_list} contains no file names")
        page_filter = {"image_filename": {"$in": names}}
        print(f"Pages: {len(names)} from {args.file_list}")

    for temperature, replicate in [(t, k) for t in temperatures for k in replicates]:
        rtag = f"r{replicate:02d}" if args.replicates else ""
        tkey = _temperature_key(temperature) + (f"_{rtag}" if rtag else "")
        tag = settings.temperature_tag(temperature) + (f"_{rtag}" if rtag else "")
        if temperature == 0.0 and replicate == 1 and args.t0_source == "audit":
            db_name = settings._audit_names()[0]
        else:
            db_name = settings.temperature_profile_names(temperature, replicate)[0]
        coll = client[db_name][args.collection or settings.MONGODB_DB_COLLECTION]
        docs = list(coll.find(page_filter, DOCUMENT_PROJECTION))
        print(f"[T={tkey}] {db_name}: {len(docs)} document(s)")
        if page_filter:
            missing = set(page_filter["image_filename"]["$in"]) - {d.get("image_filename") for d in docs}
            if missing:
                print(f"   ⚠️  {len(missing)} listed page(s) not in this run: "
                      f"{', '.join(sorted(missing)[:5])}{' ...' if len(missing) > 5 else ''}")
        if not docs:
            hint = f" --replicate {replicate}" if replicate != 1 else ""
            print(f"   ⚠️  no documents - skipped (has bulk_upload --temperature "
                  f"{_temperature_key(temperature)}{hint} run?)")
            continue

        cleaned_ds: Dict[str, Any] = {}
        raw_ds: Dict[str, Any] = {}
        metrics_ds: Dict[str, Any] = {}
        sampling_seen = defaultdict(int)
        unanalysable = 0

        for i, doc in enumerate(docs, 1):
            image_filename = doc.get("image_filename")
            if not image_filename or not doc.get("form_type") or not doc.get("raw_json"):
                unanalysable += 1
                continue

            llm_metrics = doc.get("metrics") or {}
            sampling = llm_metrics.get("sampling") or GATEWAY_DEFAULT_SAMPLING
            sampling_seen[json.dumps(sampling, sort_keys=True)] += 1
            if sampling.get("temperature") != temperature:
                print(f"   ⚠️  {image_filename}: stored temperature "
                      f"{sampling.get('temperature')} != {tkey} - skipped")
                unanalysable += 1
                continue

            analysis = asyncio.run(_analyse_document(doc))

            raw_values: Dict[str, Any] = {}
            raw_derived: Dict[str, bool] = {}
            for field in set(analysis["verbatim"]) | set(analysis["normalized"]):
                if field in analysis["verbatim"]:
                    raw_values[field] = analysis["verbatim"][field]
                    raw_derived[field] = False
                else:
                    raw_values[field] = analysis["normalized"][field]
                    raw_derived[field] = True

            if analysis["status"] == "success":
                cleaned_ds[image_filename] = {k: _json_safe(v) for k, v in analysis["cleaned"].items()}
            raw_ds[image_filename] = {k: _json_safe(v) for k, v in raw_values.items()}

            prompt_tokens = llm_metrics.get("prompt_eval_count")
            completion_tokens = llm_metrics.get("eval_count")
            metrics_ds[image_filename] = {
                "form_type": doc.get("form_type"),
                "page_number": analysis["page_number"],
                "temperature": temperature,
                "replicate": replicate,
                "sampling": sampling,
                "status": analysis["status"],
                "model": doc.get("model"),
                "backend_used": llm_metrics.get("backend_used"),
                "processing_time_llm_seconds": doc.get("processing_time_llm_seconds"),
                "gateway_latency_ms": llm_metrics.get("latency_ms"),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "done_reason": llm_metrics.get("done_reason"),
                "coverage": analysis["coverage"],
                "completeness": analysis["completeness"],
            }

            page = combined["pages"].setdefault(
                image_filename,
                {"form_type": doc.get("form_type"), "page_number": analysis["page_number"], "runs": {}},
            )
            page["runs"][tkey] = {
                "status": analysis["status"],
                "coverage": analysis["coverage"],
                "completeness": analysis["completeness"],
                "done_reason": llm_metrics.get("done_reason"),
            }
            fields = combined["fields"].setdefault(image_filename, {})
            for field in set(raw_values) | set(analysis["cleaned"]):
                fields.setdefault(field, {})[tkey] = {
                    "raw": _json_safe(raw_values.get(field)),
                    "raw_derived": raw_derived.get(field, False),
                    "cleaned": _json_safe(analysis["cleaned"].get(field)),
                }

            if i % 500 == 0:
                print(f"   ...analysed {i}/{len(docs)}")

        for name, data in (
            (f"llm_dataset_{tag}.json", cleaned_ds),
            (f"llm_dataset_raw_{tag}.json", raw_ds),
            (f"llm_metrics_{tag}.json", metrics_ds),
        ):
            with open(SCRIPT_DIR / name, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)

        combined["temperatures"][tkey] = {
            "db": db_name,
            "tag": tag,
            "temperature": temperature,
            "replicate": replicate,
            "documents": len(docs),
            "analysed": len(metrics_ds),
            "success_pages": len(cleaned_ds),
            "unanalysable": unanalysable,
            "sampling": [json.loads(s) for s in sampling_seen],
        }
        print(f"   analysed {len(metrics_ds)} ({len(cleaned_ds)} success, "
              f"{unanalysable} skipped) -> llm_dataset_{tag}.json, "
              f"llm_dataset_raw_{tag}.json, llm_metrics_{tag}.json")

    with open(SCRIPT_DIR / args.temperature_output, "w", encoding="utf-8") as f:
        json.dump(combined, f, indent=2, ensure_ascii=False)
    print(f"Combined dataset ({len(combined['fields'])} page(s), "
          f"{len(combined['temperatures'])} temperature(s)) -> {args.temperature_output}")
    client.close()


def load_documents(coll, reprocess: bool = False):
    """Load every document once; optionally re-run post-processing on it."""
    docs = list(coll.find({}, DOCUMENT_PROJECTION))
    print(f"Loaded {len(docs)} document(s)")
    if reprocess:
        asyncio.run(_reprocess_documents(docs))
    return docs


def export_collection(docs, output, documents_output, metrics_output, reprocess):
    """Write the key structure, the flattened per-page dataset and the
    per-page metrics for one database's documents (the --audit format)."""
    successful = [d for d in docs if d.get("status") == "success"]

    groups = defaultdict(lambda: None)  # group_name -> merged structure

    doc_count = 0
    skipped = 0

    for doc in successful:
        doc_count += 1

        form_type = doc.get("form_type")
        page_number = doc.get("page_number")
        cleaned_json = doc.get("cleaned_json")

        if form_type is None or page_number is None or not isinstance(cleaned_json, dict):
            skipped += 1
            continue

        group_name = f"{form_type}_{page_number}"
        groups[group_name] = merge_keys(groups[group_name], cleaned_json)

    result = {
        group_name: structure_to_output(structure)
        for group_name, structure in groups.items()
    }

    output_path = SCRIPT_DIR / output

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)

    print(f"Processed {doc_count} matching document(s) ({skipped} skipped due to missing fields).")
    print(f"Found {len(groups)} group(s): {', '.join(sorted(groups.keys()))}")
    print(f"Result written to: {output}")

    # ==================== Per-document flattened export ====================

    documents_by_filename: Dict[str, Any] = {}
    doc_total = 0
    doc_skipped = 0

    for doc in successful:
        doc_total += 1

        image_filename = doc.get("image_filename")
        cleaned_json = doc.get("cleaned_json")

        if not image_filename or not isinstance(cleaned_json, dict):
            doc_skipped += 1
            continue

        documents_by_filename[image_filename] = flatten_cleaned_json(cleaned_json)

    documents_output_path = SCRIPT_DIR / documents_output

    with open(documents_output_path, "w", encoding="utf-8") as f:
        json.dump(documents_by_filename, f, indent=2, ensure_ascii=False)

    print(
        f"Processed {doc_total} document(s) for per-file export "
        f"({doc_skipped} skipped due to missing image_filename/cleaned_json)."
    )
    print(f"Wrote {len(documents_by_filename)} document(s) to: {documents_output}")

    # ==================== Per-page timing/token metrics export ====================
    # All statuses are included: a page whose extraction failed (coverage 0)
    # still spent LLM time and tokens, which matters when comparing models.

    metrics_by_filename: Dict[str, Any] = {}
    metrics_total = 0
    metrics_skipped = 0

    for doc in docs:
        metrics_total += 1

        image_filename = doc.get("image_filename")
        if not image_filename:
            metrics_skipped += 1
            continue

        llm_metrics = doc.get("metrics") or {}
        prompt_tokens = llm_metrics.get("prompt_eval_count")
        completion_tokens = llm_metrics.get("eval_count")
        total_tokens = (
            prompt_tokens + completion_tokens
            if isinstance(prompt_tokens, int) and isinstance(completion_tokens, int)
            else None
        )

        metrics_by_filename[image_filename] = {
            "form_type": doc.get("form_type"),
            "page_number": doc.get("page_number"),
            "status": doc.get("status"),
            "model": doc.get("model"),
            "backend_used": llm_metrics.get("backend_used"),
            "processing_time_llm_seconds": doc.get("processing_time_llm_seconds"),
            "processing_time_agent_seconds": doc.get("processing_time_agent_seconds"),
            "gateway_latency_ms": llm_metrics.get("latency_ms"),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "done_reason": llm_metrics.get("done_reason"),
            "coverage": doc.get("coverage"),
            "completeness": doc.get("completeness"),
            "reprocessed": bool(reprocess),
        }

    metrics_output_path = SCRIPT_DIR / metrics_output

    with open(metrics_output_path, "w", encoding="utf-8") as f:
        json.dump(metrics_by_filename, f, indent=2, ensure_ascii=False)

    print(
        f"Processed {metrics_total} document(s) for metrics export "
        f"({metrics_skipped} skipped due to missing image_filename)."
    )
    print(f"Wrote {len(metrics_by_filename)} document(s) to: {metrics_output}")



def _audit_temperature_dbs(client) -> Dict[float, str]:
    """{temperature: db} for every temperature-sweep audit database on the
    server (<audit_db>_tNNN, written by `bulk_upload --temperature`)."""
    import re
    audit_db = settings._audit_names()[0]
    pattern = re.compile(re.escape(audit_db) + r"_t(\d{3})")
    found = {}
    for name in client.list_database_names():
        match = pattern.fullmatch(name)
        if match:
            found[int(match.group(1)) / 100] = name
    return found


def export_audit_temperatures(args) -> None:
    """--temperature: the --audit export, once per sampling temperature.

    T=0 reads the existing audit database and writes the usual *_audit.json
    files; T>0 reads <audit_db>_tNNN and writes *_audit_tNNN.json, in exactly
    the same format. 'all' covers T=0 plus every <audit_db>_tNNN database
    found on the server. Combine with --reprocess for *_reprocessed files.
    """
    collection = args.collection or settings.MONGODB_DB_COLLECTION
    client = MongoClient(settings.get_mongodb_uri())
    audit_db = settings._audit_names()[0]  # before any profile is applied

    if args.temperature == ["all"]:
        targets = {0.0: audit_db, **_audit_temperature_dbs(client)}
    else:
        targets = {}
        for value in args.temperature:
            try:
                t = float(value)
            except ValueError:
                raise SystemExit(f"--temperature: expected numbers or 'all', got {value!r}")
            settings.temperature_tag(t)  # validates range / precision
            targets[t] = audit_db if t == 0.0 else settings.temperature_profile_names(t)[0]
    if len(targets) > 1 and (args.output or args.documents_output or args.metrics_output):
        raise SystemExit("--output/--documents-output/--metrics-output need a single --temperature")

    existing = set(client.list_database_names())
    for t in sorted(targets):
        db_name = targets[t]
        tag = "" if t == 0.0 else f"_{settings.temperature_tag(t)}"
        suffix = f"_audit{tag}" + ("_reprocessed" if args.reprocess else "")
        print(f"\n[T={t:g}] Reading {db_name}.{collection}")
        if db_name not in existing:
            print(f"   ⚠️  database {db_name} does not exist - skipped "
                  f"(has `bulk_upload --temperature {t:g}` run?)")
            continue

        docs = load_documents(client[db_name][collection], reprocess=args.reprocess)
        # Records without echoed sampling were decoded with the gateway defaults (T=0).
        mismatched = sum(
            1 for d in docs
            if ((d.get("metrics") or {}).get("sampling") or GATEWAY_DEFAULT_SAMPLING).get("temperature") != t
        )
        if mismatched:
            print(f"   ⚠️  {mismatched} document(s) record a sampling temperature other than {t:g}")

        export_collection(
            docs,
            args.output or f"mongodb_key_structure{suffix}.json",
            args.documents_output or f"llm_dataset{suffix}.json",
            args.metrics_output or f"llm_metrics{suffix}.json",
            args.reprocess,
        )
    client.close()



def main():

    parser = argparse.ArgumentParser(
        description="Extract unique cleaned_json key structure grouped by form_type/page_number."
    )
    parser.add_argument(
        "--audit",
        action="store_true",
        help=(
            "Read from the audit profile's database (QWEN_MODEL_COMPARE results) "
            "and add an '_audit' suffix to every output filename"
        ),
    )
    parser.add_argument(
        "--reprocess",
        action="store_true",
        help=(
            "Re-run the current post-model processing on each record's stored "
            "raw_json (read-only) instead of using the stored cleaned_json"
        ),
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Database name (default: MONGODB_DB_NAME, or the audit DB with --audit)",
    )
    parser.add_argument(
        "--collection",
        default=None,
        help=f"Collection name (default: {settings.MONGODB_DB_COLLECTION})",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Path to write the combined output JSON (default: mongodb_key_structure[_audit].json)",
    )
    parser.add_argument(
        "--documents-output",
        default=None,
        help=(
            "Path to write the {image_filename: flattened cleaned_json} JSON "
            "covering every document in the collection "
            "(default: llm_dataset[_audit].json)"
        ),
    )
    parser.add_argument(
        "--metrics-output",
        default=None,
        help=(
            "Path to write the per-page {image_filename: timing/token metrics} "
            "JSON covering every document regardless of status "
            "(default: llm_metrics[_audit].json)"
        ),
    )
    parser.add_argument(
        "--temperatures",
        type=float,
        nargs="+",
        default=None,
        metavar="T",
        help=(
            "Temperature-sweep error analysis: build raw + cleaned datasets for "
            "these temperatures (e.g. 0 0.25 0.5 0.75 1.0) from the databases "
            "written by `bulk_upload --temperature`. Always re-runs the current "
            "post-processing on stored raw_json (read-only). Ignores --audit/"
            "--reprocess/--db and the other output options."
        ),
    )
    parser.add_argument(
        "--t0-source",
        choices=["audit", "temperature"],
        default="audit",
        help=(
            "With --temperatures: where T=0 is read from. 'audit' (default) "
            "reuses the existing --audit run (greedy decoding, same model); "
            "'temperature' reads a `bulk_upload --temperature 0` run (<audit_db>_t000)"
        ),
    )
    parser.add_argument(
        "--temperature-output",
        default=None,
        help=(
            "With --temperatures: combined {image: {field: {temperature: {raw, cleaned}}}} "
            "output (default llm_dataset_temperatures.json, or "
            "llm_dataset_temperatures_replicates.json with --replicates)"
        ),
    )
    parser.add_argument(
        "--replicates",
        type=int,
        nargs="+",
        default=None,
        metavar="K",
        help=(
            "With --temperatures: also export these repeats of each temperature "
            "(bulk_upload --replicate K; 1 = the original run), e.g. "
            "--temperatures 0 --replicates 1 2 3 4 5. Repeat K>=2 reads "
            "<audit_db>_tNNN_rKK. Every run, repeat 1 included, writes "
            "llm_dataset_tNNN_rKK.json etc., so the temperature-sweep files "
            "(llm_dataset_tNNN.json) are never overwritten."
        ),
    )
    parser.add_argument(
        "--file-list",
        default=None,
        help=(
            "With --temperatures: export only these pages (one image name per "
            "line) from every run, e.g. tests/replicate_sample.txt for the "
            "repeat runs"
        ),
    )
    parser.add_argument(
        "--temperature",
        nargs="+",
        default=None,
        metavar="T",
        help=(
            "The --audit export (same files and format) for temperature-sweep "
            "audit runs: one or more temperatures (e.g. 0.25 0.5 1.0) or 'all'. "
            "T=0 reads the audit DB and writes *_audit.json; T>0 reads "
            "<audit_db>_tNNN and writes *_audit_tNNN.json. 'all' = T=0 plus "
            "every <audit_db>_tNNN database on the server. Implies --audit; "
            "--db is ignored. Combine with --reprocess as usual."
        ),
    )
    args = parser.parse_args()

    if args.temperatures is not None and args.temperature is not None:
        parser.error("use either --temperatures (sweep analysis) or --temperature (audit export)")

    if args.file_list is not None and args.temperatures is None:
        parser.error("--file-list only applies together with --temperatures")
    if args.replicates is not None and args.temperatures is None:
        parser.error("--replicates only applies together with --temperatures")
    if args.temperature_output is None:
        args.temperature_output = (
            "llm_dataset_temperatures_replicates.json" if args.replicates
            else "llm_dataset_temperatures.json"
        )

    if args.temperatures is not None:
        for t in args.temperatures:
            settings.temperature_tag(t)  # validates range / precision
        for k in args.replicates or []:
            try:
                settings.replicate_tag(k)
            except ValueError as e:
                parser.error(f"--replicates: {e}")
        export_temperature_datasets(args)
        return

    if args.temperature is not None:
        export_audit_temperatures(args)
        return

    # Defaults are resolved after parsing so --audit can switch the DB name
    # (settings.apply_audit_profile mutates the shared settings instance).
    if args.audit:
        settings.apply_audit_profile()
    suffix = ("_audit" if args.audit else "") + ("_reprocessed" if args.reprocess else "")
    args.db = args.db or settings.MONGODB_DB_NAME
    args.collection = args.collection or settings.MONGODB_DB_COLLECTION
    args.output = args.output or f"mongodb_key_structure{suffix}.json"
    args.documents_output = args.documents_output or f"llm_dataset{suffix}.json"
    args.metrics_output = args.metrics_output or f"llm_metrics{suffix}.json"
    print(f"Reading {args.db}.{args.collection}")

    client = MongoClient(settings.get_mongodb_uri())
    coll = client[args.db][args.collection]

    docs = load_documents(coll, reprocess=args.reprocess)
    export_collection(docs, args.output, args.documents_output, args.metrics_output, args.reprocess)

    client.close()


if __name__ == "__main__":
    main()