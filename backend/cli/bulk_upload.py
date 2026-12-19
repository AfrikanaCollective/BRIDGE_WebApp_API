# backend/cli/bulk_upload.py
"""
CLI utility for bulk uploading and processing form images directly via the LLM gateway.

Usage:
    python -m cli.bulk_upload --directory /opt/bridge_images
    python -m cli.bulk_upload --directory /opt/bridge_images --recursive
    python -m cli.bulk_upload --directory /opt/bridge_images --skip-existing
    python -m cli.bulk_upload --directory /opt/bridge_images --skip-existing --skip-failed
    python -m cli.bulk_upload --file /opt/bridge_images/form_001.png --form-type ITF
    python -m cli.bulk_upload --directory /opt/bridge_images --concurrency 5 --max-retries 4
    python -m cli.bulk_upload --file /opt/bridge_images/NAR_72001218_page_1.png --form-type NAR --max-retries 3
    python -m cli.bulk_upload --directory /opt/bridge_images --audit --skip-existing
    python -m cli.bulk_upload --directory /opt/bridge_images --temperature 0.5 --skip-existing
    python -m cli.bulk_upload --directory /opt/bridge_images --recursive --skip-existing --resize-width 1500
    python -m cli.bulk_upload --directory /opt/bridge_images --recursive --skip-existing --resize-width 1500 --fallback-model

Resizing like the web form (--resize-width W):
    The web upload route shrinks every page to 1500 px wide before extraction;
    this CLI sends the original scan unless --resize-width is given. Pages that
    fail at full resolution (status "failed": nothing extracted) usually succeed
    resized. With --skip-existing only failed/missing pages are re-processed,
    and their records are updated in place (records are keyed by filename).
    The resized image, not the original, is what gets stored in MinIO - as with
    the web form.

Fallback model (--fallback-model [MODEL], production only):
    A page "fails" either with a gateway error that survives --max-retries, or
    with an answer from which nothing could be extracted (stored with status
    "failed"). The second kind is not retried: at T=0 the same image gets the
    same answer. With --fallback-model, a page that fails either way is
    processed once more with MODEL (bare flag: QWEN_MODEL_COMPARE from .env),
    and its record is updated in place. The record's `model` field shows which
    model answered; the run summary lists the pages the fallback rescued.

Temperature-sweep error analysis (--temperature T):
    Runs QWEN_MODEL_COMPARE exactly like --audit, but with explicit sampling
    options and into a separate MongoDB database and MinIO bucket per
    temperature (e.g. <audit_db>_t050 / <audit-bucket>-t050). Production and
    the existing audit DB/bucket are never written. Run once per
    temperature; --skip-existing makes a run resumable. Requires the gateway
    (qwen-api-service) to accept temperature/top_k/top_p/seed on
    /generate-with-image; responses from a gateway that ignores them are
    rejected.

        for T in 0.25 0.5 0.75 1.0; do
            python -m backend.cli.bulk_upload --directory /opt/bridge_images \\
                --temperature $T --skip-existing --concurrency 3
        done

Repeatability (--replicate K, with --temperature):
    Re-processes the same pages at the same temperature into a separate
    destination per repeat (<audit_db>_tNNN_rKK / <audit-bucket>-tNNN-rKK).
    Repeat 1 is the original run (at T=0: the audit run), so repeats start
    at 2. Use --file-list to process only a sample of pages (see
    backend/tests/draw_replicate_sample.py), and --require-backend to make
    every repeat use the Ollama server the original run used. Keep
    --concurrency the same in every repeat (batching can change the
    arithmetic). Defaults: T=0 -> top_k 1, seed 42 (the gateway defaults,
    i.e. exactly the audit run's settings); T>0 -> top_k 40, seed 42+K-1.

        for K in 2 3 4 5; do
            python -m cli.bulk_upload --directory /opt/bridge_images --recursive \\
                --file-list tests/replicate_sample.txt --temperature 0 --replicate $K \\
                --require-backend ollama-secondary --concurrency 3 --skip-existing
        done
"""

import re
import sys
import asyncio
import logging
import random
import tempfile
from pathlib import Path
from typing import Optional, List
from dataclasses import dataclass, field

# When invoked as `python -m backend.cli.bulk_upload` from the project root,
# `backend/` is not automatically on sys.path. Insert it so that the same
# absolute imports used by main.py and server.py resolve correctly.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import click

from config.settings import settings
from clients.mongo_client import MongoClient
from clients.minio_client import MinIOClient
from services.storage_service import StorageService
from services.form_processor import FormProcessor

ALLOWED_EXTENSIONS = settings.ALLOWED_EXTENSIONS

# Filenames per MongoDB query in the --skip-existing pre-pass.
SKIP_CHECK_BATCH = 1000

# Form ID in filenames such as NAR_40000001_page_2.png -> "40000001".
FORM_ID_RE = re.compile(r"^[A-Za-z]+[_-](\d+)")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


@dataclass
class UploadResult:
    """Result of a single file upload."""
    file_path: Path
    success: bool
    processing_id: Optional[str] = None
    status: Optional[str] = None
    error: Optional[str] = None
    form_type: Optional[str] = None
    skipped: bool = False
    model: Optional[str] = None          # model that produced the stored result
    fallback_used: bool = False


@dataclass
class BulkUploadSummary:
    """Summary of bulk upload results."""
    total_files: int
    successful_uploads: int
    failed_uploads: int
    skipped_files: int
    total_processing_time_seconds: float
    errors: List[str] = field(default_factory=list)
    fallback_rescued: List[str] = field(default_factory=list)


class BulkUploadCLI:
    """
    Bulk upload handler that calls FormProcessor directly,
    bypassing the HTTP layer entirely.
    """

    def __init__(self):
        self.form_processor: Optional[FormProcessor] = None
        self.mongo_client: Optional[MongoClient] = None
        self.minio_client: Optional[MinIOClient] = None
        self.results: List[UploadResult] = []
        # Width (px) to resize each page to before extraction, as the web
        # upload route does (1500); None sends the original image.
        self.resize_width: Optional[int] = None
        # Model for a second attempt at pages that fail (None: no fallback).
        self.fallback_model: Optional[str] = None

    # ==================== SERVICE LIFECYCLE ====================

    async def _init_services(self) -> None:
        """
        Bootstrap MongoDB, MinIO, StorageService and FormProcessor
        using the same configuration path as main.py lifespan.
        """
        logger.info("🔧 Initializing services...")
        logger.info(f"   PROMPTS_DIR: {settings.PROMPTS_DIR}")

        mongo_client = MongoClient(
            uri=settings.get_mongodb_uri(),
            db_name=settings.MONGODB_DB_NAME,
        )
        health = await mongo_client.health_check()
        if not health["connected"]:
            raise RuntimeError(f"MongoDB health check failed: {health.get('error')}")
        logger.info(f"✅ MongoDB connected: {settings.MONGODB_DB_NAME}")

        minio_cfg = settings.get_minio_config()
        minio_client = MinIOClient(
            endpoint=minio_cfg["endpoint"],
            access_key=minio_cfg["access_key"],
            secret_key=minio_cfg["secret_key"],
            bucket_name=minio_cfg["bucket_name"],
            secure=minio_cfg["secure"],
            region=minio_cfg["region"],
        )
        await minio_client.ensure_bucket_exists()
        logger.info(f"✅ MinIO connected: {minio_cfg['bucket_name']}")

        storage_service = StorageService(
            mongo_client=mongo_client,
            minio_client=minio_client,
            db_name=settings.MONGODB_DB_NAME,
            collection_name=settings.MONGODB_DB_COLLECTION,
        )

        # Assign to instance only after all checks pass so fields are always
        # either both-None (pre-init) or both-set (post-init).
        self.mongo_client = mongo_client
        self.minio_client = minio_client
        self.form_processor = FormProcessor(
            storage_service=storage_service,
            mongo_client=self.mongo_client,
        )
        logger.info("✅ Services ready")

    async def _close_services(self) -> None:
        """Close all service connections gracefully."""
        if self.mongo_client is not None:
            await self.mongo_client.close()
        if self.minio_client is not None:
            await self.minio_client.close()

    # ==================== SKIP-EXISTING CHECK ====================

    async def _ensure_filename_index(self) -> None:
        """
        Index `image_filename` (with `status`) in the active profile's
        collection. Without it every lookup by filename (the skip check here
        and the upsert in StorageService) scans every result document.
        Idempotent: a no-op when the index already exists.
        """
        assert self.mongo_client is not None, "_init_services must be called first"
        collection = self.mongo_client.get_collection(settings.MONGODB_DB_COLLECTION)
        name = await collection.create_index([("image_filename", 1), ("status", 1)])
        logger.info(f"✅ Index ready: {settings.MONGODB_DB_COLLECTION}.{name}")

    async def _db_statuses(self, filenames: List[str]) -> dict:
        """
        Map each of `filenames` that has a record in the active profile's
        database (production, or audit under --audit) to its set of statuses.

        Matches on `image_filename`, the field StorageService writes. Queries
        in batches of SKIP_CHECK_BATCH names and fetches only filename and
        status. Errors propagate: a failed check must not be mistaken for
        "not processed" (that would silently re-send files to the LLM).
        """
        assert self.mongo_client is not None, "_init_services must be called first"
        collection = self.mongo_client.get_collection(settings.MONGODB_DB_COLLECTION)
        statuses: dict = {}
        for start in range(0, len(filenames), SKIP_CHECK_BATCH):
            batch = filenames[start:start + SKIP_CHECK_BATCH]
            cursor = collection.find(
                {"image_filename": {"$in": batch}},
                {"image_filename": 1, "status": 1, "_id": 0},
            )
            async for doc in cursor:
                statuses.setdefault(doc["image_filename"], set()).add(doc.get("status"))
        return statuses

    async def _count_db_success(self, form_type: str, page: Optional[int]) -> int:
        """Successful records in the database for one form type / page."""
        assert self.mongo_client is not None, "_init_services must be called first"
        collection = self.mongo_client.get_collection(settings.MONGODB_DB_COLLECTION)
        query = {"form_type": form_type, "status": "success"}
        if page is not None:
            query["page_number"] = page
        return await collection.count_documents(query)

    async def _split_existing(
        self,
        files: List[Path],
        form_type: Optional[str] = None,
        skip_failed: bool = False,
    ) -> tuple[List[Path], List[Path]]:
        """
        Split `files` into (already processed, still to process) before any
        processing starts, one form type / page group at a time
        (e.g. ITF_page_1, NAR_page_1, NAR_page_2).

        A file counts as processed when a record with its name has status
        "success"; files whose record is "failed" are retried, unless
        `skip_failed` is set, in which case any existing record counts as done. The name looked up is the one
        FormProcessor stores: the file's resolved name (differs for symlinks).
        Files whose resolved name repeats (e.g. copies in subfolders under
        --recursive) are processed once.

        Per group the log shows files, unique form IDs, matches in the database
        (success / failed), files to process, and successful database records
        for that form type and page that match no file here (records saved
        under other names, or from images no longer in the folder).
        """
        groups: dict[tuple[str, Optional[int]], List[Path]] = {}
        for fp in files:
            stored = fp.resolve()        # the name FormProcessor saves
            ft = (form_type or FormProcessor.extract_form_type_from_filename(stored.name)
                  or "UNKNOWN").upper()
            groups.setdefault((ft, FormProcessor.extract_page_number(stored)), []).append(fp)

        existing: List[Path] = []
        pending: List[Path] = []
        for (ft, page), group in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)):
            label = f"{ft}_page_{page}" if page is not None else f"{ft}_no_page"
            by_name: dict[str, Path] = {}
            for fp in group:
                by_name.setdefault(fp.resolve().name, fp)
            ids = {m.group(1) for m in (FORM_ID_RE.search(n) for n in by_name) if m}
            statuses = await self._db_statuses(list(by_name))
            success = {n for n, st in statuses.items() if "success" in st}
            failed = {n for n, st in statuses.items() if "success" not in st}
            done = success | failed if skip_failed else success
            todo = [fp for n, fp in by_name.items() if n not in done]
            existing.extend(fp for n, fp in by_name.items() if n in done)
            pending.extend(todo)

            db_success = await self._count_db_success(ft, page) if ft != "UNKNOWN" else 0
            logger.info(
                f"   {label}: {len(group)} files ({len(ids)} unique IDs) | in DB: "
                f"{len(success)} success, {len(failed)} failed"
                f"{' (skipped)' if skip_failed else ' (retried)'} | to process: {len(todo)} | "
                f"DB success records with no file here: {max(db_success - len(success), 0)}"
            )
            if len(by_name) < len(group):
                logger.warning(f"   {label}: {len(group) - len(by_name)} files share a name "
                               f"with another file; each name is processed once")
            if len(ids) < len(by_name):
                logger.warning(f"   {label}: {len(by_name) - len(ids)} files have no form ID "
                               f"or repeat an ID under another name")
        return existing, pending

    # ==================== CORE PROCESSING ====================

    async def _process_file(
        self,
        file_path: Path,
        form_type: Optional[str] = None,
        max_retries: int = 3,
    ) -> UploadResult:
        """
        Process a single file through FormProcessor.process().

        Retries on transient gateway errors, respecting the retryable
        and retry_after fields returned by _call_qwen_api.
        """
        resolved_form_type = form_type or FormProcessor.extract_form_type_from_filename(
            file_path.name
        )
        if not resolved_form_type:
            return UploadResult(
                file_path=file_path,
                success=False,
                error="Cannot detect form type from filename and no --form-type supplied",
            )

        assert self.form_processor is not None, "_init_services must be called first"

        if self.resize_width:
            # Same steps as the web route's simple resize: RGB, LANCZOS to the
            # target width, saved as PNG under the stored name (the resolved
            # name, as without resizing) so the record and --skip-existing
            # lookups are unchanged.
            with tempfile.TemporaryDirectory(prefix="bulk_resize_") as tmp:
                try:
                    resized = await asyncio.to_thread(
                        _resize_to_width, file_path, self.resize_width, Path(tmp)
                    )
                except Exception as e:
                    return UploadResult(
                        file_path=file_path,
                        success=False,
                        error=f"Resize failed: {e}",
                        form_type=resolved_form_type,
                    )
                return await self._process_with_retries(
                    file_path, resized, resolved_form_type, max_retries
                )
        return await self._process_with_retries(
            file_path, file_path, resolved_form_type, max_retries
        )

    async def _process_with_retries(
        self,
        file_path: Path,
        image_path: Path,
        resolved_form_type: str,
        max_retries: int,
    ) -> UploadResult:
        """Run the page with the main model; if it fails and a fallback model
        is set, run it once more with that model."""
        res = await self._attempt(file_path, image_path, resolved_form_type, max_retries)
        if res.success or not self.fallback_model:
            return res
        logger.warning(
            f"🔁 {file_path.name} failed with {settings.QWEN_MODEL} ({res.error}); "
            f"retrying with fallback model {self.fallback_model}"
        )
        fb = await self._attempt(
            file_path, image_path, resolved_form_type, max_retries,
            model=self.fallback_model,
        )
        fb.fallback_used = True
        if fb.success:
            logger.info(f"✅ {file_path.name} rescued by fallback model {self.fallback_model}")
        else:
            fb.error = f"{res.error}; fallback {self.fallback_model}: {fb.error}"
        return fb

    async def _attempt(
        self,
        file_path: Path,
        image_path: Path,
        resolved_form_type: str,
        max_retries: int,
        model: Optional[str] = None,
    ) -> UploadResult:
        """Run FormProcessor on image_path (file_path, or its resized copy),
        retrying transient gateway errors. A result from which nothing was
        extracted (coverage 0, stored as "failed") counts as a failure."""
        assert self.form_processor is not None, "_init_services must be called first"
        last_error: Optional[str] = None
        model_used = model or settings.QWEN_MODEL

        for attempt in range(max_retries):
            try:
                result = await self.form_processor.process(
                    image_path=str(image_path),
                    form_type=resolved_form_type,
                    save_to_storage=True,
                    model=model,
                )
            except Exception as e:
                last_error = str(e)
                logger.error(f"❌ Exception processing {file_path.name}: {e}", exc_info=True)
                if attempt < max_retries - 1:
                    await asyncio.sleep(2 ** attempt)
                continue

            if "error" not in result:
                # Same rule StorageService uses to store status "failed".
                nothing_extracted = result.get("coverage", 0.0) == 0.0
                return UploadResult(
                    file_path=file_path,
                    success=not nothing_extracted,
                    processing_id=result.get("mongo_id"),
                    status="failed" if nothing_extracted else "completed",
                    error=("Nothing extracted (record stored as failed)"
                           if nothing_extracted else None),
                    form_type=resolved_form_type,
                    model=result.get("model") or model_used,
                )

            last_error = result.get("error", "unknown error")
            retryable = result.get("retryable", False)

            if retryable and attempt < max_retries - 1:
                # Honour gateway Retry-After if present, else exponential backoff
                delay = result.get("retry_after") or (2 ** attempt)
                logger.warning(
                    f"⚠️  Retryable error for {file_path.name} "
                    f"({last_error}), waiting {delay:.0f}s "
                    f"(attempt {attempt + 1}/{max_retries})"
                )
                await asyncio.sleep(delay)
                continue

            # Non-retryable or final attempt
            break

        return UploadResult(
            file_path=file_path,
            success=False,
            error=last_error,
            form_type=resolved_form_type,
            model=model_used,
        )

    # ==================== FILE DISCOVERY ====================

    def _find_image_files(
        self,
        directory: Path,
        recursive: bool = False,
        file_type: Optional[str] = None,
        shuffle: bool = False,
    ) -> List[Path]:
        """
        Find all image files in directory.

        Args:
            directory: Directory to search
            recursive: Whether to search subdirectories
            file_type: Optional file type filter (e.g., 'ITF', 'NAR', 'DSC').
                       If provided, only files with this substring in name followed
                       by an underscore (i.e. "ITF_") with the optional underscore
                       before (i.e. "_ITF_") are returned.
                       Matches patterns: "ITF_", "_ITF_".
            shuffle: Whether to return shuffled list (only applies when file_type
                     is specified). Default: False (returns sorted list)

        Returns:
            List of image file paths, shuffled if file_type is provided and
            shuffle=True, otherwise sorted

        """
        image_extensions = {
            ext if ext.startswith(".") else f".{ext}"
            for ext in ALLOWED_EXTENSIONS
        }

        if not directory.exists():
            raise ValueError(f"Directory not found: {directory}")

        def matches_file_type(filename: str, ft: str) -> bool:
            ft_upper = ft.upper()
            return (
                f"{ft_upper}_" in filename.upper()
                or f"_{ft_upper}_" in filename.upper()
            )

        candidates = directory.rglob("*") if recursive else directory.glob("*")
        files = [
            f for f in candidates
            if f.is_file()
            and f.suffix.lower() in image_extensions
            and (file_type is None or matches_file_type(f.name, file_type))
        ]

        if shuffle:
            random.shuffle(files)
            return files
        return sorted(files)

    # ==================== BATCH PROCESSING ====================

    async def process_directory(
        self,
        directory: Path,
        recursive: bool = False,
        skip_existing: bool = False,
        skip_failed: bool = False,
        form_type: Optional[str] = None,
        concurrency: int = 3,
        max_retries: int = 3,
        file_list: Optional[set] = None,
    ) -> BulkUploadSummary:
        """Process all images in a directory with bounded concurrency.

        file_list: if given, only files whose name (or symlink target name)
        is in it are processed - e.g. the page sample of a repeatability run.
        """
        logger.info(f"📁 Processing directory: {directory}")
        logger.info(f"   Recursive: {recursive} | Skip existing: {skip_existing} | "
                    f"Skip failed: {skip_failed} | "
                    f"Concurrency: {concurrency} | Max retries: {max_retries}")

        files = self._find_image_files(
            directory,
            recursive=recursive,
            file_type=form_type,
            shuffle=True,
        )

        if not files:
            logger.warning(f"⚠️  No image files found in {directory}")
            return BulkUploadSummary(
                total_files=0,
                successful_uploads=0,
                failed_uploads=0,
                skipped_files=0,
                total_processing_time_seconds=0.0,
            )

        if file_list is not None:
            files = [
                f for f in files
                if f.name in file_list or f.resolve().name in file_list
            ]
            found = {f.name for f in files} | {f.resolve().name for f in files}
            missing = sorted(file_list - found)
            logger.info(f"📋 File list: {len(file_list)} names, {len(files)} matching files found")
            if missing:
                logger.warning(
                    f"⚠️  {len(missing)} listed file(s) not found in {directory}"
                    f"{' (try --recursive)' if not recursive else ''}: "
                    f"{', '.join(missing[:5])}{' ...' if len(missing) > 5 else ''}"
                )
            if not files:
                logger.warning("⚠️  No listed files found - nothing to do")
                return BulkUploadSummary(
                    total_files=0,
                    successful_uploads=0,
                    failed_uploads=0,
                    skipped_files=0,
                    total_processing_time_seconds=0.0,
                )

        logger.info(f"Found {len(files)} image files")

        import time
        start_time = time.time()

        # Skip-existing pre-pass: settle which files are done before any LLM
        # call, so the processing queue only holds files that need work.
        self.results = []
        to_process = files
        if skip_existing:
            logger.info("🔎 Checking for already-processed files (by form type and page)...")
            await self._ensure_filename_index()
            existing, to_process = await self._split_existing(
                files, form_type=form_type, skip_failed=skip_failed
            )
            self.results.extend(
                UploadResult(file_path=fp, success=True, skipped=True, form_type=form_type)
                for fp in existing
            )
            logger.info(f"⊘ Skipping {len(existing)} already-processed files; "
                        f"{len(to_process)} left to process "
                        f"(check took {time.time() - start_time:.1f}s)")

        semaphore = asyncio.Semaphore(concurrency)
        completed = 0

        async def bounded_process(fp: Path) -> UploadResult:
            nonlocal completed
            async with semaphore:
                res = await self._process_file(
                    fp,
                    form_type=form_type,
                    max_retries=max_retries,
                )
                completed += 1
                _log_file_result(res, completed, len(to_process))
                return res

        raw = await asyncio.gather(
            *[bounded_process(f) for f in to_process],
            return_exceptions=True,
        )

        # Normalise any unexpected exceptions returned by gather
        for item, orig_path in zip(raw, to_process):
            if isinstance(item, BaseException):
                self.results.append(
                    UploadResult(file_path=orig_path, success=False, error=str(item))
                )
            else:
                self.results.append(item)

        elapsed = time.time() - start_time

        summary = BulkUploadSummary(
            total_files=len(self.results),
            successful_uploads=sum(1 for r in self.results if r.success and not r.skipped),
            failed_uploads=sum(1 for r in self.results if not r.success),
            skipped_files=sum(1 for r in self.results if r.skipped),
            total_processing_time_seconds=elapsed,
            errors=[f"{r.file_path.name}: {r.error}" for r in self.results
                    if r.error is not None and not r.skipped],
            fallback_rescued=[r.file_path.name for r in self.results
                              if r.fallback_used and r.success],
        )

        self._display_summary(summary)
        return summary

    async def process_single_file(
        self,
        file_path: Path,
        form_type: Optional[str] = None,
        max_retries: int = 3,
    ) -> UploadResult:
        """Process a single image file."""
        logger.info(f"📄 Processing file: {file_path}")
        result = await self._process_file(
            file_path,
            form_type=form_type,
            max_retries=max_retries,
        )
        if result.success:
            logger.info(f"✅ File processed (ID: {result.processing_id})")
        else:
            logger.error(f"❌ File failed: {result.error}")
        return result

    # ==================== ENTRY POINT ====================

    async def run(
        self,
        directory: Optional[str],
        file: Optional[str],
        recursive: bool,
        skip_existing: bool,
        form_type: Optional[str],
        concurrency: int,
        max_retries: int,
        prompts_dir: Optional[str] = None,
        skip_failed: bool = False,
        audit: bool = False,
        temperature: Optional[float] = None,
        top_k: int = 40,
        top_p: float = 1.0,
        seed: Optional[int] = 42,
        replicate: int = 1,
        file_list: Optional[set] = None,
        require_backend: Optional[str] = None,
        resize_width: Optional[int] = None,
        fallback_model: Optional[str] = None,
    ) -> None:
        """Initialise services, run processing, and always close services."""
        self.resize_width = resize_width
        self.fallback_model = fallback_model
        if fallback_model:
            logger.info(f"   Fallback model: {fallback_model} (for pages that fail with {settings.QWEN_MODEL})")
        if resize_width:
            logger.info(f"   Resize width: {resize_width}px (as the web upload route)")
        if temperature is not None:
            # Implies the audit profile; must also happen before _init_services.
            settings.apply_temperature_profile(
                temperature, top_k=top_k, top_p=top_p, seed=seed, replicate=replicate
            )
        elif audit:
            # Must happen before _init_services: clients and services read
            # db/bucket names when they are constructed.
            settings.apply_audit_profile()
        if require_backend:
            settings.REQUIRED_LLM_BACKEND = require_backend
            logger.info(f"   Required backend: {require_backend} (other servers' answers are retried)")
        if prompts_dir:
            settings.PROMPTS_DIR = str(Path(prompts_dir).resolve())
            logger.info(f"   PROMPTS_DIR override: {settings.PROMPTS_DIR}")
        await self._init_services()
        try:
            if file:
                await self.process_single_file(
                    file_path=Path(file),
                    form_type=form_type,
                    max_retries=max_retries,
                )
            else:
                assert directory is not None
                await self.process_directory(
                    directory=Path(directory),
                    recursive=recursive,
                    skip_existing=skip_existing,
                    skip_failed=skip_failed,
                    form_type=form_type,
                    concurrency=concurrency,
                    max_retries=max_retries,
                    file_list=file_list,
                )
        finally:
            await self._close_services()

    # ==================== DISPLAY ====================

    @staticmethod
    def _display_summary(summary: BulkUploadSummary) -> None:
        logger.info("=" * 80)
        logger.info("📊 BULK UPLOAD SUMMARY")
        logger.info("=" * 80)
        logger.info(f"Total files processed:  {summary.total_files}")
        logger.info(f"Successful uploads:     {summary.successful_uploads}")
        logger.info(f"Failed uploads:         {summary.failed_uploads}")
        logger.info(f"Skipped files:          {summary.skipped_files}")
        logger.info(f"Total processing time:  {summary.total_processing_time_seconds:.2f}s")

        if summary.failed_uploads > 0:
            logger.warning("⚠️  Failed files:")
            for error in summary.errors:
                logger.warning(f"   - {error}")

        if summary.skipped_files > 0:
            logger.info(f"ℹ️  Skipped {summary.skipped_files} already-processed files")

        if summary.fallback_rescued:
            logger.info(f"🔁 Rescued by the fallback model ({len(summary.fallback_rescued)}):")
            for name in summary.fallback_rescued:
                logger.info(f"   - {name}")

        logger.info("=" * 80)


# ==================== HELPERS ====================

def _resize_to_width(src: Path, width: int, out_dir: Path) -> Path:
    """Resize src to `width` px wide (aspect kept) into out_dir under its
    resolved name; mirrors AdaptivePreprocessor's simple_resize_only path."""
    from PIL import Image

    out = out_dir / src.resolve().name
    with Image.open(src) as im:
        img = im.convert("RGB")
        dpi = im.info.get("dpi", (150, 150))
    w, h = img.size
    img = img.resize((width, int(h * width / w)), Image.Resampling.LANCZOS)
    img.save(out, "PNG", dpi=dpi)
    logger.info(f"   Resized {src.name}: {w}x{h} -> {img.size[0]}x{img.size[1]}")
    return out


def _log_file_result(result: UploadResult, idx: int, total: int) -> None:
    prefix = f"[{idx}/{total}] {result.file_path.name}"
    if result.skipped:
        logger.info(f"⊘ {prefix} — skipped")
    elif result.success:
        via = f" via fallback {result.model}" if result.fallback_used else ""
        logger.info(f"✅ {prefix} — ok{via} (ID: {result.processing_id})")
    else:
        logger.error(f"❌ {prefix} — {result.error}")


def _read_file_list(path: Path) -> set:
    """File names from a list: one per line, or a CSV's image_filename column.
    Directories are stripped, blank lines and '#' comments ignored."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if path.suffix.lower() == ".csv":
        import csv
        rows = csv.DictReader(lines)
        if "image_filename" not in (rows.fieldnames or []):
            raise click.UsageError(f"{path}: a CSV file list needs an image_filename column")
        values = [row["image_filename"] for row in rows]
    else:
        values = lines
    return {
        Path(v.strip()).name for v in values
        if v.strip() and not v.strip().startswith("#")
    }


# ==================== CLI ====================

@click.command()
@click.option(
    "--directory",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    help="Directory containing images to process",
    default=None,
)
@click.option(
    "--file",
    type=click.Path(exists=True, file_okay=True, dir_okay=False),
    help="Single file to process",
    default=None,
)
@click.option("--recursive", is_flag=True, help="Process subdirectories recursively", default=False)
@click.option(
    "--skip-existing",
    is_flag=True,
    default=False,
    help=(
        "Skip files that already have a successful result in MongoDB. All files are "
        "checked up front (one form type/page group at a time, batched, via an "
        "index on image_filename) before any processing starts."
    ),
)
@click.option(
    "--skip-failed",
    is_flag=True,
    default=False,
    help=(
        "With --skip-existing: also treat files whose record has status 'failed' "
        "(nothing extracted) as done, instead of retrying them."
    ),
)
@click.option(
    "--form-type",
    type=str,
    help="Override form type detection (ITF, NAR, etc.)",
    default=None,
)
@click.option(
    "--concurrency",
    type=int,
    default=3,
    show_default=True,
    help="Number of files to process in parallel",
)
@click.option(
    "--max-retries",
    type=int,
    default=3,
    show_default=True,
    help="Retry attempts for transient LLM gateway errors",
)
@click.option(
    "--prompts-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    default=None,
    help="Override the prompts directory (e.g. /opt/dataBRIDGE/backend/prompts)",
)
@click.option(
    "--audit",
    is_flag=True,
    default=False,
    help=(
        "Use the audit profile: QWEN_MODEL_COMPARE, the audit MongoDB database "
        "and the audit MinIO bucket. Responses served by any other model are rejected."
    ),
)
@click.option(
    "--temperature",
    type=click.FloatRange(0.0, 2.0),
    default=None,
    help=(
        "Temperature-sweep error analysis: QWEN_MODEL_COMPARE (implies --audit) "
        "with this sampling temperature, written to a per-temperature MongoDB "
        "database and MinIO bucket (<audit_db>_tNNN / <audit-bucket>-tNNN). "
        "At most two decimal places."
    ),
)
@click.option(
    "--top-k",
    type=click.IntRange(min=1),
    default=None,
    help=(
        "Sampling top_k for --temperature runs (1 = greedy: temperature would have "
        "no effect). Default: 1 at temperature 0 (the gateway default, as in the "
        "audit run), else 40."
    ),
)
@click.option(
    "--top-p",
    type=click.FloatRange(0.0, 1.0, min_open=True),
    default=1.0,
    show_default=True,
    help="Sampling top_p for --temperature runs (1.0 = no nucleus truncation)",
)
@click.option(
    "--seed",
    type=int,
    default=None,
    help=(
        "Sampling seed for --temperature runs (fixed -> reproducible draws). "
        "Default: 42, or 42+K-1 for --replicate K at temperature > 0 (a new "
        "draw per repeat; at temperature 0 the seed has no effect and stays 42)."
    ),
)
@click.option(
    "--replicate",
    type=click.IntRange(2, 99),
    default=None,
    help=(
        "Repeatability: write this repeat (2, 3, ...) of the --temperature run to "
        "its own DB/bucket (<audit_db>_tNNN_rKK). Repeat 1 is the original run."
    ),
)
@click.option(
    "--file-list",
    type=click.Path(exists=True, file_okay=True, dir_okay=False),
    default=None,
    help=(
        "With --directory: only process files named in this file (one name per "
        "line; a .csv uses its image_filename column), e.g. a repeatability sample."
    ),
)
@click.option(
    "--require-backend",
    type=str,
    default=None,
    help=(
        "Only accept answers served by this gateway backend (metrics.backend_used, "
        "e.g. ollama-secondary); others are discarded and retried."
    ),
)
@click.option(
    "--resize-width",
    type=click.IntRange(min=100),
    default=None,
    help=(
        "Resize each page to this width (px) before extraction, as the web form "
        "does (1500). Default: send the original image."
    ),
)
@click.option(
    "--fallback-model",
    is_flag=False,
    flag_value="__compare__",
    default=None,
    help=(
        "Process pages that fail with QWEN_MODEL once more with this model "
        "(bare flag: QWEN_MODEL_COMPARE from .env). Production runs only."
    ),
)
def bulk_upload(
    directory: Optional[str],
    file: Optional[str],
    recursive: bool,
    skip_existing: bool,
    skip_failed: bool,
    form_type: Optional[str],
    concurrency: int,
    max_retries: int,
    prompts_dir: Optional[str],
    audit: bool,
    temperature: Optional[float],
    top_k: Optional[int],
    top_p: float,
    seed: Optional[int],
    replicate: Optional[int],
    file_list: Optional[str],
    require_backend: Optional[str],
    resize_width: Optional[int],
    fallback_model: Optional[str],
) -> None:
    """
    Bulk process form images directly via the LLM gateway.

    Examples:
        # Process entire directory recursively with 5 parallel workers
        python -m backend.cli.bulk_upload --directory ./bridge_images --recursive --concurrency 5

        # Process single file with form type override
        python -m backend.cli.bulk_upload --file ./form_001.png --form-type NAR

        # Process directory, skip files already in MongoDB
        python -m backend.cli.bulk_upload --directory ./bridge_images --skip-existing

        # Audit run with QWEN_MODEL_COMPARE into the audit DB/bucket
        python -m backend.cli.bulk_upload --directory ./bridge_images --audit --skip-existing

        # Temperature-sweep run (QWEN_MODEL_COMPARE, own DB/bucket for T=0.5)
        python -m backend.cli.bulk_upload --directory ./bridge_images --temperature 0.5 --skip-existing

        # Repeatability: repeat 2 of the T=0 run, sampled pages only, one server
        python -m backend.cli.bulk_upload --directory ./bridge_images --recursive \\
            --file-list replicate_sample.txt --temperature 0 --replicate 2 \\
            --require-backend ollama-secondary --skip-existing
    """
    if not directory and not file:
        click.echo("❌ Error: Must provide either --directory or --file")
        sys.exit(1)

    if directory and file:
        click.echo("❌ Error: Cannot provide both --directory and --file")
        sys.exit(1)

    if skip_failed and not skip_existing:
        click.echo("❌ Error: --skip-failed only applies together with --skip-existing")
        sys.exit(1)

    if temperature is None and (top_k is not None or top_p != 1.0 or seed is not None):
        click.echo("❌ Error: --top-k/--top-p/--seed only apply together with --temperature")
        sys.exit(1)
    if replicate is not None and temperature is None:
        click.echo("❌ Error: --replicate only applies together with --temperature")
        sys.exit(1)
    if file_list and not directory:
        click.echo("❌ Error: --file-list only applies together with --directory")
        sys.exit(1)
    if temperature is not None:
        try:
            settings.temperature_tag(temperature)
        except ValueError as e:
            click.echo(f"❌ Error: --temperature: {e}")
            sys.exit(1)
        # T=0: the gateway defaults (top_k 1, seed 42) = the audit run's settings.
        # T>0: a new seed per repeat, so repeats are independent draws.
        if top_k is None:
            top_k = 1 if temperature == 0 else 40
        if seed is None:
            seed = 42 if temperature == 0 else 42 + (replicate or 1) - 1

    if fallback_model:
        if audit or temperature is not None:
            click.echo("❌ Error: --fallback-model is for production runs only "
                       "(not with --audit or --temperature)")
            sys.exit(1)
        if fallback_model == "__compare__":
            fallback_model = (settings.QWEN_MODEL_COMPARE or "").strip()
            if not fallback_model:
                click.echo("❌ Error: --fallback-model without a value needs "
                           "QWEN_MODEL_COMPARE in backend/.env")
                sys.exit(1)
        if fallback_model == settings.QWEN_MODEL:
            click.echo(f"❌ Error: --fallback-model is the main model ({fallback_model})")
            sys.exit(1)

    names = None
    if file_list:
        names = _read_file_list(Path(file_list))
        if not names:
            click.echo(f"❌ Error: --file-list {file_list} contains no file names")
            sys.exit(1)

    cli = BulkUploadCLI()

    try:
        asyncio.run(
            cli.run(
                directory=directory,
                file=file,
                recursive=recursive,
                skip_existing=skip_existing,
                skip_failed=skip_failed,
                form_type=form_type,
                concurrency=concurrency,
                max_retries=max_retries,
                prompts_dir=prompts_dir,
                audit=audit,
                temperature=temperature,
                top_k=top_k if top_k is not None else 40,
                top_p=top_p,
                seed=seed if seed is not None else 42,
                replicate=replicate or 1,
                file_list=names,
                require_backend=require_backend,
                resize_width=resize_width,
                fallback_model=fallback_model,
            )
        )
    except KeyboardInterrupt:
        logger.warning("\n⚠️  Process interrupted by user")
        sys.exit(1)
    except Exception as e:
        logger.error(f"❌ Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    bulk_upload()
