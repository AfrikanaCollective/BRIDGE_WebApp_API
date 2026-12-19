# backend/services/form_processor.py
"""
Form processor service that orchestrates the entire flow:
Image → LLM → Agent Processing → Storage

"""

import re
import json
import asyncio
import aiohttp
import logging
from pathlib import Path
from typing import Optional, Dict, Any, Tuple
from datetime import datetime, UTC

from config.settings import settings
from agents.itf_agent import ITFAgent
from agents.nar_agent import NARAgent
from services.storage_service import StorageService

logger = logging.getLogger(__name__)

# Form type agent mapping
FORM_TYPE_AGENTS = {
    "ITF": ITFAgent,
    "NAR": NARAgent,
}


class FormProcessor:
    """
    Main form processor that orchestrates the entire pipeline.

    Pipeline:
    1. Image validation
    2. Prompt loading/validation
    3. LLM processing (Qwen)
    4. Agent-based data extraction
    5. Storage (MongoDB + MinIO)
    """

    def __init__(
        self,
        storage_service: StorageService,
        mongo_client=None,
    ):
        """
        Initialize form processor.

        Args:
            storage_service: StorageService instance for persistence
            mongo_client: Optional MongoClient instance (for health checks)

        Raises:
            ValueError: If storage_service is None
        """
        if storage_service is None:
            raise ValueError("storage_service cannot be None")

        # ✅ Store as both self.storage AND self.storage_service
        # Health check expects self.storage_service
        self.storage = storage_service
        self.storage_service = storage_service

        # ✅ Store mongo_client for health checks
        self.mongo_client = mongo_client

        # ✅ Get SSL context for secure connections
        self.ssl_context = settings.get_ssl_context()

        logger.info("📋 data BRIDGE LLM form processor initialized")
        logger.debug(f"   Storage service: {type(self.storage).__name__}")
        logger.debug(f"   Mongo client: {'initialized' if mongo_client else 'not provided'}")
        logger.debug(f"   SSL context: {'configured' if self.ssl_context else 'not configured'}")

    @staticmethod
    def extract_page_number(image_path: Path) -> Optional[int]:
        """
        Extract page number from image filename.

        Supports patterns like:
        - ITF_40000071_page_1.png -> 1
        - ITF_40000071_p1.png -> 1
        - ITF_40000071_1.png -> 1

        Args:
            image_path: Path to image file

        Returns:
            int: Page number if found, None otherwise
        """
        filename = image_path.stem.lower()

        # Try "page_N" pattern
        match = re.search(r'page[_-]?(\d+)', filename)
        if match:
            return int(match.group(1))

        # Try "_pN" pattern
        match = re.search(r'_p(\d+)$', filename)
        if match:
            return int(match.group(1))

        # Try trailing number pattern
        match = re.search(r'_(\d+)$', filename)
        if match:
            return int(match.group(1))

        return None

    @staticmethod
    def extract_form_type_from_filename(file_name: str) -> Optional[str]:
        """
        Extract form type from filename.

        Supports patterns like:
        - ITF_40000071_page_1.png -> ITF
        - NAR_40000071_p1.png -> NAR
        - DSC_40000071_1.png -> DSC
        - ITF-40000071-page-1.png -> ITF
        - itf_form_001.png -> ITF

        Args:
            file_name: Filename string (e.g., from file.filename)

        Returns:
            str: Form type if found (uppercase), None otherwise
        """
        if not file_name or not isinstance(file_name, str):
            return None

        # Get the stem (filename without extension)
        stem = Path(file_name).stem.upper()

        logger.debug(f"🔍 Extracting form type from: {file_name} (stem: {stem})")

        # Known form type prefixes
        FORM_TYPES = settings.FORM_TYPES

        # Try exact prefix match (e.g., "ITF_40000071_page_1")
        for form_type in FORM_TYPES:
            if stem.startswith(form_type):
                # Ensure it's a word boundary (e.g., ITF- or ITF_)
                if len(stem) > len(form_type):
                    next_char = stem[len(form_type)]
                    if next_char in ["_", "-"]:
                        logger.debug(f"✅ Detected form type: {form_type}")
                        return form_type

        # Try pattern matching with regex (e.g., "FORM_ITF_001")
        pattern = r"(?:^|_|-)(" + "|".join(FORM_TYPES) + r")(?:_|-|$)"
        match = re.search(pattern, stem)
        if match:
            form_type = match.group(1)
            logger.debug(f"✅ Detected form type (regex): {form_type}")
            return form_type

        # Try containment check as last resort (e.g., "MY_ITF_FORM")
        for form_type in FORM_TYPES:
            if form_type in stem.split("_") or form_type in stem.split("-"):
                logger.debug(f"✅ Detected form type (containment): {form_type}")
                return form_type

        logger.warning(f"⚠️  Could not detect form type from: {file_name}")
        return None

    @staticmethod
    def load_prompt_from_file(
        form_type: str,
        page_number: Optional[int] = None,
        use_fallback: bool = True,
    ) -> str:
        """
        Load prompt from file based on form type and page number.

        Args:
            form_type: Form type identifier (e.g., 'ITF', 'NAR')
            page_number: Page number (optional)
            use_fallback: Use DEFAULT.txt if specific prompt not found

        Returns:
            str: Prompt text loaded from file

        Raises:
            FileNotFoundError: If prompt file not found and fallback disabled
            ValueError: If form_type is invalid
        """
        form_type_upper = form_type.upper().strip()

        if not form_type_upper:
            raise ValueError("form_type cannot be empty")

        # Build filename
        if page_number is not None:
            prompt_filename = f"{form_type_upper}_{page_number}.txt"
        else:
            prompt_filename = f"{form_type_upper}.txt"

        prompt_path = Path(settings.PROMPTS_DIR) / prompt_filename

        logger.debug(f"🔍 Looking for prompt: {prompt_path}")

        # Try specific prompt first
        if prompt_path.exists():
            try:
                content = prompt_path.read_text(encoding="utf-8").strip()
                logger.info(f"📄 Loaded prompt from: {prompt_filename}")
                return content
            except Exception as e:
                logger.error(f"❌ Error reading prompt file: {e}")
                if not use_fallback:
                    raise

        # Try fallback prompt
        if use_fallback and settings.DEFAULT_PROMPT_FALLBACK:
            fallback_path = Path(settings.PROMPTS_DIR) / settings.DEFAULT_PROMPT_FILE

            if fallback_path.exists():
                try:
                    content = fallback_path.read_text(encoding="utf-8").strip()
                    logger.warning(f"⚠️  Using fallback prompt")
                    return content
                except Exception as e:
                    logger.error(f"❌ Error reading fallback: {e}")
                    raise

        raise FileNotFoundError(
            f"Prompt not found: {prompt_filename} or {settings.DEFAULT_PROMPT_FILE}"
        )

    @staticmethod
    def strip_markdown_code_blocks(text: str) -> str:
        """Strip markdown code blocks from text."""
        if not isinstance(text, str):
            return text

        pattern = r"```(?:json|python|javascript|yaml)?\n(.*?)\n```"
        match = re.search(pattern, text, re.DOTALL)

        if match:
            content = match.group(1)
            logger.debug(f"🔍 Stripped markdown code block")
            return content

        return text

    @staticmethod
    def get_agent_for_form_type(form_type: str):
        """
        Get the appropriate agent for the given form type.

        Args:
            form_type: Form type identifier (e.g., 'ITF', 'NAR')

        Returns:
            Agent class (not instantiated)

        Raises:
            ValueError: If form type is not supported
        """
        form_type_upper = form_type.upper().strip()

        if form_type_upper not in FORM_TYPE_AGENTS:
            supported = ", ".join(FORM_TYPE_AGENTS.keys())
            raise ValueError(
                f"Unsupported form type: '{form_type}'. "
                f"Supported: {supported}"
            )

        return FORM_TYPE_AGENTS[form_type_upper]

    async def _process_with_agent(
        self,
        response_text: str,
        image_path: Path,
        form_type: str = "ITF",
        page_number: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], str, Optional[Any], Optional[Any]]:
        """
        Process LLM response through form agent.

        Args:
            response_text: Raw LLM response text
            image_path: Path to original image
            form_type: Form type identifier
            page_number: Page number (optional)

        Returns:
            Tuple of (raw_json, cleaned_json, case_summary, coverage, completeness)
        """
        try:
            form_type_upper = form_type.upper()
            logger.debug(f"🤖 Processing with {form_type_upper} agent...")

            # Parse raw response
            try:
                raw_json = json.loads(response_text)
                logger.debug(f"✅ Parsed response as JSON")
            except json.JSONDecodeError:
                logger.warning(f"⚠️  Response is not valid JSON")
                raw_json = {"response": response_text}

            # Get agent
            try:
                agent_class = self.get_agent_for_form_type(form_type)
            except ValueError as e:
                logger.warning(f"⚠️  {str(e)}")
                return (raw_json, {}, f"Agent error: {str(e)}", None, None)

            # Create temp markdown file
            temp_md = Path(
                f"{settings.UPLOAD_TEMP_DIR}/{form_type_upper.lower()}_{image_path.stem}.md"
            )
            temp_md.parent.mkdir(parents=True, exist_ok=True)

            if isinstance(raw_json, dict):
                md_content = f"\n```json\n"
                md_content += json.dumps(raw_json, indent=2)
                md_content += "\n```\n"
            else:
                md_content = f"\n{response_text}\n"

            temp_md.write_text(md_content, encoding="utf-8")
            logger.debug(f"📝 Created temp markdown: {temp_md}")

            # Process with agent
            if page_number is None:
                page_number = self.extract_page_number(image_path) or 1

            agent = agent_class(page_number)

            # Call appropriate method
            if hasattr(agent, "process_itf_file"):
                result = await agent.process_itf_file(str(temp_md))
            elif hasattr(agent, "process_nar_file"):
                result = await agent.process_nar_file(str(temp_md))
            elif hasattr(agent, "process_file"):
                result = await agent.process_file(str(temp_md))
            else:
                raise AttributeError("Agent missing process method")

            # Cleanup
            try:
                temp_md.unlink()
            except Exception as e:
                logger.warning(f"⚠️  Could not cleanup temp file: {e}")

            # Extract results
            if result.get("status") == "success":
                cleaned_json = (
                    result.get("sections")
                    or result.get("data")
                    or result.get("cleaned_data")
                    or {}
                )
                case_summary = result.get("summary") or result.get("report") or ""
                coverage = result.get("coverage")
                completeness = result.get("completeness")

                logger.info(f"✅ Agent processing complete")
                return raw_json, cleaned_json, case_summary, coverage, completeness
            else:
                error_msg = result.get("error", "Unknown error")
                logger.warning(f"⚠️  Agent error: {error_msg}")
                return raw_json, {}, f"Agent error: {error_msg}", None, None

        except Exception as e:
            logger.error(f"❌ Agent processing failed: {e}", exc_info=True)
            try:
                raw_json = json.loads(response_text)
            except:
                raw_json = {"response": response_text}

            return raw_json, {}, f"Error: {str(e)}", None, None

    async def process(
        self,
        image_path: str,
        prompt: Optional[str] = None,
        form_type: str = "ITF",
        page_number: Optional[int] = None,
        case_id: Optional[str] = None,
        save_to_storage: bool = True,
        process_with_agent: bool = True,
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Process a form image through the complete pipeline.

        This is the main entry point for form processing and is expected
        by the health check and upload routes.

        Pipeline:
        1. Validate image
        2. Load/validate prompt
        3. Send to Qwen LLM
        4. Process with form agent
        5. Save to MongoDB + MinIO

        Args:
            image_path: Path to form image
            prompt: Custom prompt (loads from file if None)
            form_type: Form type (default: ITF)
            page_number: Page number for prompt
            case_id: Optional case ID for organization
            save_to_storage: Save results to MongoDB/MinIO
            process_with_agent: Process response with form agent
            model: Model to request for this call only (default
                settings.QWEN_MODEL). Used by bulk_upload --fallback-model;
                per call, so concurrent pages are unaffected.

        Returns:
            dict: Complete processing result including:
                - response: LLM response text
                - raw_json: Parsed JSON response
                - cleaned_json: Extracted structured data
                - case_summary: Human-readable summary
                - metadata: Processing metadata
                - mongo_id: MongoDB document ID (if saved)

        Raises:
            FileNotFoundError: If image or prompt file not found
            ValueError: If form type unsupported or API error
        """
        image_path = Path(image_path).resolve()
        form_type_upper = form_type.upper()

        # ==================== STEP 1: VALIDATE IMAGE ====================
        if not image_path.exists():
            raise FileNotFoundError(f"Image not found: {image_path}")

        file_size_mb = image_path.stat().st_size / (1024 * 1024)
        logger.info(f"📸 Processing: {image_path.name} ({file_size_mb:.2f} MB)")
        logger.info(f"📋 Form Type: {form_type_upper}")

        # ==================== STEP 2: LOAD/VALIDATE PROMPT ====================
        if prompt is None:
            # Auto-detect page number if not provided
            if page_number is None:
                detected = self.extract_page_number(image_path)
                if detected:
                    page_number = detected
                    logger.debug(f"🔍 Auto-detected page: {page_number}")

            # Load prompt from file
            prompt = self.load_prompt_from_file(
                form_type=form_type,
                page_number=page_number,
                use_fallback=True,
            )

        logger.debug(f"💬 Prompt: {prompt[:100]}...")

        # ==================== STEP 3: SEND TO LLM ====================
        requested_model = model or settings.QWEN_MODEL
        logger.info(f"🔗 Sending to Qwen: {settings.QWEN_SERVICE_URL} (model={requested_model})")

        start_time = datetime.now(UTC)
        result = await self._call_qwen_api(image_path, prompt, model=requested_model)
        llm_elapsed = (datetime.now(UTC) - start_time).total_seconds()

        if "error" in result:
            logger.error(f"❌ LLM error: {result['error']}")
            return result

        # Audit profile only: the gateway's failover chains are
        # heterogeneous, so a busy/unhealthy backend can make a different
        # model answer. Such a response must never be stored as the audit
        # model's result. Treated as retryable: the requested backend is
        # usually back after a short wait.
        if settings.AUDIT_PROFILE_ACTIVE:
            served_model = result.get("model")
            if served_model != requested_model:
                logger.error(
                    f"❌ Served model mismatch: requested {requested_model}, "
                    f"served {served_model} (gateway failover) - result discarded"
                )
                return {
                    "error": "Served model mismatch",
                    "details": (
                        f"requested {requested_model}, served {served_model}"
                    ),
                    "status": None,
                    "retryable": True,
                    "retry_after": None,
                }

        # Repeatability runs only (--require-backend): every repeat must be
        # served by the same Ollama server. The gateway picks the server, so
        # a response from another one is discarded and retried, exactly like
        # a served-model mismatch.
        if settings.REQUIRED_LLM_BACKEND:
            served_backend = (result.get("metrics") or {}).get("backend_used")
            if served_backend != settings.REQUIRED_LLM_BACKEND:
                logger.error(
                    f"❌ Served backend mismatch: required {settings.REQUIRED_LLM_BACKEND}, "
                    f"served {served_backend} - result discarded"
                )
                return {
                    "error": "Served backend mismatch",
                    "details": (
                        f"required {settings.REQUIRED_LLM_BACKEND}, served {served_backend}"
                    ),
                    "status": None,
                    "retryable": True,
                    "retry_after": None,
                }

        # Temperature profile only: the gateway echoes the sampling options it
        # applied in metrics.sampling. A gateway without sampling support
        # silently ignores the extra form fields and decodes greedily, which
        # would store a T=0 result under a T>0 label. Not retryable: the
        # gateway must be updated first.
        if settings.LLM_SAMPLING_OPTIONS:
            applied = (result.get("metrics") or {}).get("sampling") or {}
            mismatched = {
                name: (wanted, applied.get(name))
                for name, wanted in settings.LLM_SAMPLING_OPTIONS.items()
                if wanted is not None and applied.get(name) != wanted
            }
            if mismatched:
                logger.error(
                    f"❌ Gateway did not apply the requested sampling options "
                    f"(requested, applied): {mismatched} - result discarded"
                )
                return {
                    "error": "Sampling options not applied by gateway",
                    "details": (
                        f"(requested, applied): {mismatched}. Update qwen-api-service "
                        f"so /generate-with-image accepts temperature/top_k/top_p/seed."
                    ),
                    "status": None,
                    "retryable": False,
                    "retry_after": None,
                }

        response_text = result.get("response", "")
        response_text = self.strip_markdown_code_blocks(response_text)

        # ==================== STEP 4: PROCESS WITH AGENT ====================
        if process_with_agent:
            start_process_time = datetime.now(UTC)
            logger.info(f"🤖 Processing with {form_type_upper} agent...")
            raw_json, cleaned_json, case_summary, coverage, completeness = await self._process_with_agent(
                response_text,
                image_path,
                form_type=form_type,
                page_number=page_number,
            )

            agent_elapsed = (datetime.now(UTC) - start_process_time).total_seconds()

            result["raw_json"] = raw_json
            result["cleaned_json"] = cleaned_json
            result["case_summary"] = case_summary
            result["coverage"] = coverage
            result["completeness"] = completeness
        else:
            try:
                result["raw_json"] = json.loads(response_text)
            except:
                result["raw_json"] = {"response": response_text}

            result["cleaned_json"] = {}
            result["case_summary"] = ""

        result["form_type"] = form_type_upper
        result["agent_processed"] = process_with_agent

        # ==================== STEP 5: SAVE TO STORAGE ====================
        mongo_id = None
        if save_to_storage:
            logger.info(f"💾 Saving to storage...")

            # Save to MongoDB + MinIO
            mongo_id = await self.storage.save_form_processing_result(
                result=result,
                image_filename=image_path.name,
                form_type=form_type_upper,
                metadata={
                    "case_id": image_path.name,
                    "page_number": page_number,
                    "file_size_mb": file_size_mb,
                    "processing_time_llm_seconds": llm_elapsed,
                    "processing_time_agent_seconds": agent_elapsed
                },
            )

            # Also save original document
            doc_key = await self.storage.save_form_document(
                file_path=str(image_path),
                form_type=form_type_upper,
                case_id=case_id,
            )

            if mongo_id:
                result["mongo_id"] = mongo_id
                logger.info(f"✅ Saved with ID: {mongo_id}")
            if doc_key:
                result["document_s3_key"] = doc_key
                logger.info(f"✅ Document saved to S3: {doc_key}")

        return result

    async def process_form(
        self,
        image_path: str,
        prompt: Optional[str] = None,
        form_type: str = "ITF",
        page_number: Optional[int] = None,
        case_id: Optional[str] = None,
        save_to_storage: bool = True,
        process_with_agent: bool = True,
    ) -> Dict[str, Any]:
        """
        Alias for process() method for backward compatibility.

        Delegates to the main process() method.
        """
        return await self.process(
            image_path=image_path,
            prompt=prompt,
            form_type=form_type,
            page_number=page_number,
            case_id=case_id,
            save_to_storage=save_to_storage,
            process_with_agent=process_with_agent,
        )

    async def _call_qwen_api(
        self,
        image_path: Path,
        prompt: str,
        timeout: int = 900,
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Call the LLM gateway with image and prompt.

        Args:
            image_path: Path to image file
            prompt: Text prompt
            timeout: Request timeout in seconds. Keep this generous —
                gateway failover to a secondary backend can trigger a cold
                model load (tens of seconds); that's expected, not a fault.

        Returns:
            dict: On success, the gateway's legacy body
                ``{response, model, timestamp, metrics}``.
            On failure, an error dict with:
                - error:       short label, e.g. "Gateway error 429"
                - details:     human-readable message from the gateway
                - status:      HTTP status code (int), or None for
                               transport-level failures (timeout, conn reset)
                - retryable:   bool — safe to retry with backoff
                - retry_after: float seconds if the gateway sent Retry-After,
                               else None (this endpoint usually doesn't —
                               use your own backoff)

        Note:
            Uses SSL context from settings for self-signed certificate handling.
            Requires a seeded gateway API key (settings.QWEN_SERVICE_API_KEY,
            provisioned via `python -m gateway.admin.seed`); a missing or
            revoked key returns a non-retryable 401.
        """
        # 4xx = caller/config problem, don't retry; 5xx + 429 = transient.
        RETRYABLE_STATUS = {429, 500, 502, 503, 504}

        headers = {"Authorization": f"Bearer {settings.QWEN_SERVICE_API_KEY}"}

        try:
            with open(image_path, "rb") as f:
                data = aiohttp.FormData()
                data.add_field("image", f, filename=image_path.name)
                data.add_field("prompt", prompt)
                data.add_field("model", model or settings.QWEN_MODEL)
                # Temperature-sweep runs only (settings.apply_temperature_profile);
                # None in production, so no extra fields are sent.
                for name, value in (settings.LLM_SAMPLING_OPTIONS or {}).items():
                    if value is not None:
                        data.add_field(name, str(value))

                connector = aiohttp.TCPConnector(ssl=self.ssl_context)
                timeout_obj = aiohttp.ClientTimeout(total=timeout)

                async with aiohttp.ClientSession(connector=connector) as session:
                    async with session.post(
                        f"{settings.QWEN_SERVICE_URL}/generate-with-image",
                        data=data,
                        headers=headers,
                        timeout=timeout_obj,
                    ) as response:
                        if response.status == 200:
                            result = await response.json()
                            logger.info("✅ Received LLM response")
                            return result

                        # Gateway no longer returns 200-with-error-body.
                        # Every failure is a real status code + a JSON
                        # {"detail": "..."} body (falls back to text if the
                        # body isn't JSON, e.g. a proxy 502).
                        try:
                            body = await response.json(content_type=None)
                            detail = body.get("detail", body) if isinstance(body, dict) else body
                        except (ValueError, aiohttp.ClientError):
                            detail = await response.text()

                        retry_after = response.headers.get("Retry-After")
                        try:
                            retry_after = float(retry_after) if retry_after else None
                        except ValueError:
                            retry_after = None

                        retryable = response.status in RETRYABLE_STATUS
                        logger.error(
                            f"❌ Gateway error {response.status} "
                            f"(retryable={retryable}): {detail}"
                        )
                        return {
                            "error": f"Gateway error {response.status}",
                            "details": detail,
                            "status": response.status,
                            "retryable": retryable,
                            "retry_after": retry_after,
                        }

        except asyncio.TimeoutError:
            logger.error(f"❌ Request timed out after {timeout}s")
            return {
                "error": "Time-out error",
                "details": f"No response after {timeout}s",
                "status": None,
                "retryable": True,
                "retry_after": None,
            }
        except aiohttp.ClientError as e:
            logger.error(f"❌ Request failed: {e}")
            return {
                "error": str(e),
                "details": repr(e),
                "status": None,
                "retryable": True,
                "retry_after": None,
            }
        except Exception as e:
            logger.error(f"❌ Unexpected error: {e}", exc_info=True)
            return {
                "error": str(e),
                "details": repr(e),
                "status": None,
                "retryable": False,
                "retry_after": None,
            }
