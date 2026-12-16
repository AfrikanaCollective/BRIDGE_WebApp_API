"""
Application settings loaded from environment variables and .env file.
"""
import ssl
import json
import logging
from typing import Any, Dict, List, Optional
from pathlib import Path
from urllib.parse import quote_plus
from pydantic_settings import BaseSettings
from pydantic import Field, field_validator


logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application configuration settings."""

    # ==================== API Configuration ====================
    API_TITLE: str = Field(default="BRIDGE Form Processor API")
    API_VERSION: str = Field(default="1.0.0")
    DEBUG: bool = Field(default=False)
    API_HOST: str = Field(default="0.0.0.0")
    API_PORT: int = Field(default=6443)
    ROOT_PATH: str = Field(default="/dataclerk-ai")

    # ==================== SSL/TLS CONFIGURATION ====================
    USE_HTTPS: bool = Field(default=True, env="USE_HTTPS")
    SSL_CERT_FILE: str = Field(default="/app/certs/public.crt", env="SSL_CERT_FILE")
    SSL_KEY_FILE: str = Field(default="/app/certs/private.key", env="SSL_KEY_FILE")
    SSL_VERIFY: bool = Field(default=False, env="SSL_VERIFY")

    # ==================== CORS ====================
    CORS_ORIGINS: List[str] = Field(
        default=["http://localhost:3000", "https://bridge.kemri-wellcome.org"]
    )
    CORS_CREDENTIALS: bool = Field(default=True)
    CORS_METHODS: List[str] = Field(default=["*"])
    CORS_HEADERS: List[str] = Field(default=["*"])
    EXPOSE_HEADERS: List[str] = Field(default=["*"])

    # ==================== MongoDB ====================
    MONGODB_URL: str = Field(default="mongodb://root:password@localhost:27017")
    MONGODB_HOST: str = Field(default="localhost", env="MONGODB_HOST")
    MONGODB_PORT: int = Field(default=27017, env="MONGODB_PORT")
    MONGODB_USERNAME: str = Field(default="root", env="MONGODB_USERNAME")
    MONGODB_PASSWORD: str = Field(default="pass", env="MONGODB_PASSWORD")
    MONGODB_AUTH_SOURCE: str = Field(default="admin", env="MONGODB_AUTH_SOURCE")
    MONGODB_DB_NAME: str = Field(default="bridge_form_processor", env="MONGODB_DB_NAME")
    MONGODB_DB_COLLECTION: str = Field(
        default="webui_form_processor_stats",
        env="MONGODB_DB_COLLECTION"
    )
    MONGODB_PATIENT_SUMMARY_COLLECTION: str = Field(
        default="patient_summary",
        env="MONGODB_PATIENT_SUMMARY_COLLECTION"
    )
    MONGODB_CHANGE_STREAM_STATE_COLLECTION: str = Field(
        default="change_stream_state",
        env="MONGODB_CHANGE_STREAM_STATE_COLLECTION"
    )
    ENABLE_CHANGE_STREAM_WATCHER: bool = Field(
        default=True,
        env="ENABLE_CHANGE_STREAM_WATCHER"
    )
    MONGODB_VIZ_COLLECTION: str = Field(
        default="patient_summary_viz",
        env="MONGODB_VIZ_COLLECTION"
    )
    MONGODB_VIZ_STREAM_STATE_COLLECTION: str = Field(
        default="viz_stream_state",
        env="MONGODB_VIZ_STREAM_STATE_COLLECTION"
    )
    ENABLE_VIZ_STREAM_WATCHER: bool = Field(
        default=True,
        env="ENABLE_VIZ_STREAM_WATCHER"
    )
    MONGODB_POOL_SIZE: int = Field(default=10, env="MONGODB_POOL_SIZE")
    MONGODB_MAX_IDLE_TIME: int = Field(default=45000, env="MONGODB_MAX_IDLE_TIME")
    MONGODB_TIMEOUT: int = Field(default=5000)  # milliseconds
    MONGODB_REPLICA_SET: str = Field(default="bridge_repl", env="MONGODB_REPLICA_SET")

    # ==================== MinIO S3 ====================
    MINIO_ENDPOINT: str = Field(default="localhost:9000")
    MINIO_ACCESS_KEY: str = Field(default="minioadmin")
    MINIO_SECRET_KEY: str = Field(default="minioadmin")
    MINIO_BUCKET_NAME: str = Field(default="forms")
    MINIO_SECURE: bool = Field(default=False)
    MINIO_REGION: str = Field(default="us-east-1")

    # ==================== Qwen API (Docker Service) ====================
    QWEN_SERVICE_URL: str = Field(default="https://localhost:8443")
    # Sent to the gateway as the `model` form field on every request, so it
    # must be a model the gateway routes (gateway/admin/routing.yaml).
    QWEN_MODEL: str = Field(default="qwen3.5:9b")
    QWEN_REQUEST_TIMEOUT: int = Field(default=600)  # seconds
    QWEN_MAX_RETRIES: int = Field(default=3)
    QWEN_SERVICE_API_KEY: str = Field(default="CHANGE_ME")

    # ==================== Audit Profile ====================
    # The audit profile re-runs the exact same pipeline against a different
    # model and writes results to a separate MongoDB database and MinIO
    # bucket. It is only activated explicitly (CLI `--audit` flag ->
    # apply_audit_profile()); these values are inert otherwise.
    QWEN_MODEL_COMPARE: Optional[str] = Field(default=None)
    # Empty/unset -> derived as "{MONGODB_DB_NAME}_audit"
    MONGODB_DB_NAME_AUDIT: Optional[str] = Field(default=None)
    # Empty/unset -> derived as "{MINIO_BUCKET_NAME}-audit". S3/MinIO bucket
    # names may not contain underscores, hence the hyphen.
    MINIO_BUCKET_NAME_AUDIT: Optional[str] = Field(default=None)
    # Set to True by apply_audit_profile(). When True, FormProcessor rejects
    # any LLM response served by a model other than QWEN_MODEL (i.e. a
    # gateway failover to a different model), so it never enters the audit DB.
    AUDIT_PROFILE_ACTIVE: bool = Field(default=False)
    # Set by apply_temperature_profile() (CLI `--temperature`). When set,
    # FormProcessor sends these as extra form fields to /generate-with-image
    # and rejects any response whose echoed metrics.sampling differs (an
    # older gateway silently ignores unknown fields and decodes greedily).
    # None -> no fields sent -> gateway defaults (temperature=0, top_k=1,
    # top_p=1, seed=42), i.e. production behaviour.
    LLM_SAMPLING_OPTIONS: Optional[Dict[str, Any]] = Field(default=None)
    # Set by the CLI `--require-backend` (repeatability runs). When set,
    # FormProcessor rejects any response whose metrics.backend_used differs,
    # so every repeat is served by the same Ollama server: different servers
    # (GPUs) can decode the same greedy request differently.
    REQUIRED_LLM_BACKEND: Optional[str] = Field(default=None)

    # ==================== File Upload ====================
    MAX_FILE_SIZE: int = Field(default=15 * 1024 * 1024)  # 15MB
    ALLOWED_EXTENSIONS: List[str] = Field(
        default=["png"]
    )
    UPLOAD_TEMP_DIR: str = Field(
        default=str(Path(__file__).resolve().parent.parent / "tmp" / "uploads")
    )
    LOG_DIR: str = Field(default="/app/logs")

    # ==================== Prompts ====================
    PROMPTS_DIR: str = Field(
        default=str(Path(__file__).resolve().parent.parent / "prompts")
    )
    DEFAULT_PROMPT_FILE: str = Field(default="DEFAULT.txt")
    DEFAULT_PROMPT_FALLBACK: bool = Field(default=True)

    # ==================== Agents ====================
    AGENTS_DIR: str = Field(default="/app/agents")

    # ==================== Logging ====================
    LOG_LEVEL: str = Field(default="INFO")
    LOG_FORMAT: str = Field(
        default="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )

    # ==================== Session ====================
    SESSION_TIMEOUT_SECONDS: int = Field(default=3600) # 1 hour
    SESSION_CLEANUP_INTERVAL_SECONDS: int = Field(default=300)  # Clean up every 5 minutes

    # ==================== Form types ====================
    FORM_TYPES: List[str] = Field(
        default=["NAR"]
    )

   # ==================== Key numeric types ====================
    NUMERIC_SUFFIX_EXTRACTION_FIELDS: List[str] = Field(
        default=[
            "Age (in years)",
            "Gravida",
            "Gestation (in weeks)",
            "ANC no. of visits",
            "If YES, number",
            "No of doses",
            "Resuscitation duration (min)",
            "Pulse Rate",
            "Temp",
            "Resp Rate",
            "APGAR Score 1M",
            "APGAR Score 5M",
            "APGAR Score 10M",
            "Birth Weight (grams)",
            "Weight now (grams)"
        ]
    )

    PLACEHOLDER_VALUES: List[str] = Field(
        default=[
            '',
            'N/A',
            'n/a',
            'NA',
            'na',
            'null',
            'Null',
            'NULL',
            '-',
            '--',
            '---'
        ]
    )

    # ==================== Environment ====================
    ENVIRONMENT: str = Field(default="development")  # development, production

    class Config:
        """Pydantic settings configuration."""
        # Resolve .env relative to this file so settings load correctly
        # regardless of the working directory (server, CLI, tests, etc.).
        env_file = str(Path(__file__).resolve().parent.parent / ".env")
        env_file_encoding = "utf-8"
        case_sensitive = True
        extra = "allow"  # Allow extra fields from .env

    @field_validator('PROMPTS_DIR', 'UPLOAD_TEMP_DIR', mode='before')
    @classmethod
    def resolve_dir_paths(cls, v: str) -> str:
        """
        Resolve directory paths so they work in both Docker and bare-metal.

        Priority:
        1. If the configured path exists as-is (absolute Docker path like /app/prompts,
           or a correct absolute host path) — use it.
        2. If it's a relative path — resolve against the backend directory.
        3. If the configured absolute path doesn't exist (e.g. /app/prompts on bare-metal)
           — fall back to the backend-relative equivalent of the final path component.
        """
        _backend_dir = Path(__file__).resolve().parent.parent
        p = Path(v)

        if p.exists():
            return str(p)

        if not p.is_absolute():
            return str(_backend_dir / p)

        # Absolute path that doesn't exist (e.g. /app/tmp/uploads on bare-metal):
        # drop the container-root component (e.g. "/app") and resolve the rest
        # of the path against the backend directory, preserving any
        # intermediate segments (e.g. "tmp/uploads", not just "uploads").
        relative_parts = p.parts[2:]
        fallback = _backend_dir.joinpath(*relative_parts) if relative_parts else _backend_dir / p.name
        return str(fallback)

    @field_validator('CORS_ORIGINS', mode='before')
    @classmethod
    def parse_cors_origins(cls, v):
        """Parse CORS_ORIGINS from JSON string or list"""
        if isinstance(v, str):
            try:
                # Remove quotes and parse JSON
                v = v.strip().strip("'\"")
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError as e:
                logger.warning(f"⚠️  Failed to parse CORS_ORIGINS JSON: {e}")
                # Fallback: treat as single origin
                return [v]
        elif isinstance(v, list):
            return v
        return ["http://localhost:3000", "https://bridge.kemri-wellcome.org"]

    @field_validator('CORS_HEADERS', mode='before')
    @classmethod
    def parse_cors_headers(cls, v):
        """Parse CORS_HEADERS from JSON string or list"""
        if isinstance(v, str):
            try:
                # Remove quotes and parse JSON
                v = v.strip().strip("'\"")
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError as e:
                logger.warning(f"⚠️  Failed to parse CORS_HEADERS JSON: {e}")
                # Fallback: treat as single origin
                return [v]
        elif isinstance(v, list):
            return v
        return ["*"]

    @field_validator('CORS_METHODS', mode='before')
    @classmethod
    def parse_cors_methods(cls, v):
        """Parse CORS_METHODS from JSON string or list"""
        if isinstance(v, str):
            try:
                # Remove quotes and parse JSON
                v = v.strip().strip("'\"")
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError as e:
                logger.warning(f"⚠️  Failed to parse CORS_METHODS JSON: {e}")
                # Fallback: treat as single origin
                return [v]
        elif isinstance(v, list):
            return v
        return ["GET", "POST"]

    @field_validator('EXPOSE_HEADERS', mode='before')
    @classmethod
    def parse_expose_headers(cls, v):
        """Parse EXPOSE_HEADERS from JSON string or list"""
        if isinstance(v, str):
            try:
                # Remove quotes and parse JSON
                v = v.strip().strip("'\"")
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError as e:
                logger.warning(f"⚠️  Failed to parse EXPOSE_HEADERS JSON: {e}")
                # Fallback: treat as single origin
                return [v]
        elif isinstance(v, list):
            return v
        return ["*"]

    @field_validator('FORM_TYPES', mode='before')
    @classmethod
    def parse_form_types(cls, v):
        """Parse FORM_TYPES from JSON string or list"""
        if isinstance(v, str):
            try:
                # Remove quotes and parse JSON
                v = v.strip().strip("'\"")
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError as e:
                logger.warning(f"⚠️  Failed to parse FORM_TYPES JSON: {e}")
                # Fallback: treat as single origin
                return [v]
        elif isinstance(v, list):
            return v
        return ["NAR"]

    @field_validator('NUMERIC_SUFFIX_EXTRACTION_FIELDS', mode='before')
    @classmethod
    def parse_numeric_suffix_fields(cls, v):
        """Parse NUMERIC_SUFFIX_EXTRACTION_FIELDS from JSON string or list"""
        if isinstance(v, str):
            try:
                v = v.strip().strip("'\"")
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError as e:
                logger.warning(f"⚠️  Failed to parse NUMERIC_SUFFIX_EXTRACTION_FIELDS JSON: {e}")
                return [v]
        elif isinstance(v, list):
            return v
        return [
            "Heart Rate",
            "Respiratory Rate",
            "Temperature",
            "Blood Pressure",
            "Blood Glucose",
            "RBS",
            "Bilirubin",
            "Total serum bilirubin",
            "Hemoglobin",
            "Hematocrit",
            "Weight",
            "Length",
            "Head Circumference",
            "Chest Circumference",
            "Capillary refill",
            "Oxygen Saturation",
            "SpO2"
        ]

    @field_validator('PLACEHOLDER_VALUES', mode='before')
    @classmethod
    def parse_placeholder_vals(cls, v):
        """Parse PLACEHOLDER_VALUES from JSON string or list"""
        if isinstance(v, str):
            try:
                v = v.strip().strip("'\"")
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError as e:
                logger.warning(f"⚠️  Failed to parse PLACEHOLDER_VALUES JSON: {e}")
                return [v]
        elif isinstance(v, list):
            return v
        return [
            '',
            'N/A',
            'n/a',
            'NA',
            'na',
            'null',
            'Null',
            'NULL',
            '-',
            '--',
            '---'
        ]

    @field_validator('ALLOWED_EXTENSIONS', mode='before')
    @classmethod
    def parse_allowed_extensions(cls, v):
        """Parse ALLOWED_EXTENSIONS from JSON string or list"""
        if isinstance(v, str):
            try:
                # Remove quotes and parse JSON
                v = v.strip().strip("'\"")
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError as e:
                logger.warning(f"⚠️  Failed to parse ALLOWED_EXTENSIONS JSON: {e}")
                # Fallback: treat as single origin
                return [v]
        elif isinstance(v, list):
            return v
        return ["png"]

    def __init__(self, **data):
        """Initialize settings and log configuration."""
        super().__init__(**data)
        self.log_configuration()

    @staticmethod
    def _mask_url(url: str, show_chars: int = 3) -> str:
        """Mask sensitive parts of connection URLs."""
        if "://" not in url:
            return url

        protocol, rest = url.split("://", 1)

        # Handle format: user:password@host:port/path
        if "@" in rest:
            credentials, host_part = rest.rsplit("@", 1)
            masked_creds = credentials[:show_chars] + "*" * (len(credentials) - show_chars)
            return f"{protocol}://{masked_creds}@{host_part}"

        return f"{protocol}://{rest[:show_chars]}****"

    def get_mongodb_uri(self) -> str:
        """
        Build MongoDB connection URI with authentication.

        Handles special characters in password using URL encoding.

        Connection string format:
        mongodb://username:password@host:port/database?authSource=admin

        Returns:
            str: MongoDB connection URI

        Example:
            mongodb://admin:%40Dmin2o13%21@localhost:27017/bridge_webui_mvp?authSource=admin
        """
        # URL-encode password to handle special characters
        encoded_password = quote_plus(self.MONGODB_PASSWORD)
        encoded_username = quote_plus(self.MONGODB_USERNAME)

        uri = (
            f"mongodb://{encoded_username}:{encoded_password}@"
            f"{self.MONGODB_HOST}:{self.MONGODB_PORT}/"
            f"{self.MONGODB_DB_NAME}"
            f"?authSource={self.MONGODB_AUTH_SOURCE}"
            f"&maxPoolSize={self.MONGODB_POOL_SIZE}"
            f"&maxIdleTimeMS={self.MONGODB_MAX_IDLE_TIME}"
        )

        if self.MONGODB_REPLICA_SET:
            uri += f"&replicaSet={self.MONGODB_REPLICA_SET}"

        return uri

    def get_mongodb_uri_safe(self) -> str:
        """
        Get MongoDB URI with password masked for logging.

        Returns:
            str: MongoDB URI with password replaced by ****
        """
        encoded_username = quote_plus(self.MONGODB_USERNAME)
        uri = (
            f"mongodb://{encoded_username}:****@"
            f"{self.MONGODB_HOST}:{self.MONGODB_PORT}/"
            f"{self.MONGODB_DB_NAME}"
            f"?authSource={self.MONGODB_AUTH_SOURCE}"
        )
        return uri

    def get_minio_config(self) -> dict:
        """Get MinIO configuration dictionary."""
        return {
            "endpoint": self.MINIO_ENDPOINT,
            "access_key": self.MINIO_ACCESS_KEY,
            "secret_key": self.MINIO_SECRET_KEY,
            "bucket_name": self.MINIO_BUCKET_NAME,
            "secure": self.MINIO_SECURE,
            "region": self.MINIO_REGION,
        }

    def get_qwen_config(self) -> dict:
        """Get Qwen API configuration dictionary."""
        return {
            "service_url": self.QWEN_SERVICE_URL,
            "model": self.QWEN_MODEL,
            "timeout": self.QWEN_REQUEST_TIMEOUT,
            "max_retries": self.QWEN_MAX_RETRIES,
        }

    # ==================== SSL CONFIGURATION ====================
    def get_ssl_context(self) -> ssl.SSLContext | None:
        """
        Create SSL context for aiohttp client.
        Used for communicating with external services (Qwen, etc.) when HTTPS is enabled.

        Returns:
            ssl.SSLContext or None: SSL context for secure connections
        """
        if not self.USE_HTTPS:
            return None

        if self.SSL_VERIFY:
            # Use default context with certificate verification
            ssl_context = ssl.create_default_context()
            logger.info("✅ SSL context configured (certificate verification enabled)")
        else:
            # For self-signed certificates, disable SSL verification
            ssl_context = ssl.create_default_context()
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
            logger.info("✅ SSL context configured (self-signed certificates allowed)")

        return ssl_context

    def get_uvicorn_ssl_config(self) -> tuple[str | None, str | None]:
        """
        Prepare SSL configuration for Uvicorn server.

        Returns:
            tuple: (ssl_keyfile, ssl_certfile) or (None, None) if HTTPS disabled

        Raises:
            FileNotFoundError: If certificate or key files are missing
        """
        if not self.USE_HTTPS:
            logger.info("ℹ️  HTTPS disabled - running on HTTP")
            return None, None

        cert_path = Path(self.SSL_CERT_FILE)
        key_path = Path(self.SSL_KEY_FILE)

        # Verify certificate exists
        if not cert_path.exists():
            raise FileNotFoundError(
                f"❌ SSL certificate not found: {cert_path.absolute()}\n"
                f"   Expected at: {cert_path.absolute()}\n"
                f"   Please ensure public.crt is in the certs folder"
            )

        # Verify key exists
        if not key_path.exists():
            raise FileNotFoundError(
                f"❌ SSL key not found: {key_path.absolute()}\n"
                f"   Expected at: {key_path.absolute()}\n"
                f"   Please ensure private.key is in the certs folder"
            )

        # Verify file permissions (key should not be world-readable)
        key_stat = key_path.stat()
        if key_stat.st_mode & 0o077:
            logger.warning(
                f"⚠️  Warning: Private key may have overly permissive permissions: "
                f"{oct(key_stat.st_mode)}"
            )

        logger.info("✅ SSL certificates validated:")
        logger.info(f"   📜 Certificate: {cert_path.absolute()}")
        logger.info(f"   🔑 Key: {key_path.absolute()}")
        logger.info(f"   🔒 Verification: {'Enabled' if self.SSL_VERIFY else 'Disabled (self-signed)'}")

        return str(key_path), str(cert_path)

    # ==================== AUDIT PROFILE ====================
    def apply_audit_profile(self) -> None:
        """
        Switch this settings instance to the audit profile, in place.

        Must be called before any client/service is constructed: services
        take db/bucket names at construction time, and several constructor
        defaults are bound when their module is imported.

        Swaps QWEN_MODEL -> QWEN_MODEL_COMPARE, MONGODB_DB_NAME -> audit DB
        and MINIO_BUCKET_NAME -> audit bucket. Collection names are
        unchanged, so all post-model processing runs identically and only
        the destination differs.

        Raises:
            ValueError: if QWEN_MODEL_COMPARE is unset, or an audit DB/bucket
                name would collide with the production one.
        """
        if self.AUDIT_PROFILE_ACTIVE:
            return

        compare_model = (self.QWEN_MODEL_COMPARE or "").strip()
        if not compare_model:
            raise ValueError(
                "Audit profile requested but QWEN_MODEL_COMPARE is not set "
                "(add it to backend/.env, e.g. QWEN_MODEL_COMPARE=qwen3.6:35b)"
            )

        audit_db, audit_bucket = self._audit_names()

        if audit_db == self.MONGODB_DB_NAME:
            raise ValueError(
                f"MONGODB_DB_NAME_AUDIT ({audit_db}) must differ from MONGODB_DB_NAME"
            )
        if audit_bucket == self.MINIO_BUCKET_NAME:
            raise ValueError(
                f"MINIO_BUCKET_NAME_AUDIT ({audit_bucket}) must differ from MINIO_BUCKET_NAME"
            )
        if "_" in audit_bucket:
            raise ValueError(
                f"MINIO_BUCKET_NAME_AUDIT ({audit_bucket}) is not a valid bucket "
                f"name: S3/MinIO bucket names cannot contain underscores"
            )
        if compare_model == self.QWEN_MODEL:
            logger.warning(
                f"⚠️  QWEN_MODEL_COMPARE equals QWEN_MODEL ({compare_model}); "
                f"the audit run will re-test the production model"
            )

        logger.info("🔍 Audit profile ACTIVE")
        logger.info(f"   Model:    {self.QWEN_MODEL} -> {compare_model}")
        logger.info(f"   MongoDB:  {self.MONGODB_DB_NAME} -> {audit_db}")
        logger.info(f"   MinIO:    {self.MINIO_BUCKET_NAME} -> {audit_bucket}")

        self.QWEN_MODEL = compare_model
        self.MONGODB_DB_NAME = audit_db
        self.MINIO_BUCKET_NAME = audit_bucket
        self.AUDIT_PROFILE_ACTIVE = True

    def _audit_names(self) -> tuple:
        """(audit MongoDB db, audit MinIO bucket) derived from the production
        names. Only meaningful before apply_audit_profile() mutates them."""
        audit_db = (self.MONGODB_DB_NAME_AUDIT or "").strip() or f"{self.MONGODB_DB_NAME}_audit"
        audit_bucket = (self.MINIO_BUCKET_NAME_AUDIT or "").strip() or f"{self.MINIO_BUCKET_NAME}-audit"
        return audit_db, audit_bucket

    # ==================== TEMPERATURE PROFILE ====================
    # Temperature-sweep error analysis: the audit profile (QWEN_MODEL_COMPARE,
    # served-model check) plus explicit sampling options, writing to one
    # MongoDB database and MinIO bucket PER TEMPERATURE. Records are upserted
    # by image_filename, so temperatures must never share a destination.
    # Neither production nor the existing audit DB/bucket is ever written.

    @staticmethod
    def temperature_tag(temperature: float) -> str:
        """Name-safe tag for a temperature: 0.25 -> 't025', 1.0 -> 't100'.

        Raises:
            ValueError: outside [0, 2] or more than two decimal places
                (two temperatures must never map to the same tag).
        """
        if not 0.0 <= temperature <= 2.0:
            raise ValueError(f"temperature must be within [0, 2], got {temperature}")
        hundredths = round(temperature * 100)
        if abs(hundredths - temperature * 100) > 1e-6:
            raise ValueError(
                f"temperature must have at most two decimal places, got {temperature}"
            )
        return f"t{hundredths:03d}"

    @staticmethod
    def replicate_tag(replicate: int) -> str:
        """Name-safe tag for a repeat run: 2 -> 'r02'. Repeat 1 is the
        original run and has no tag.

        Raises:
            ValueError: outside 1..99.
        """
        if not 1 <= int(replicate) <= 99:
            raise ValueError(f"replicate must be within 1..99, got {replicate}")
        return "" if int(replicate) == 1 else f"r{int(replicate):02d}"

    def temperature_profile_names(self, temperature: float, replicate: int = 1) -> tuple:
        """(MongoDB db, MinIO bucket) for a temperature-sweep run, without
        mutating settings. e.g. 0.25 -> ('<audit_db>_t025', '<audit-bucket>-t025').

        replicate >= 2 names a repeat of that run (repeatability analysis):
        0.25, replicate 3 -> ('<audit_db>_t025_r03', '<audit-bucket>-t025-r03').
        Repeat 1 is the original run. (At T=0 the original is usually the
        audit run itself; see extract_key_structure --t0-source.)

        Raises:
            RuntimeError: if a profile was already applied (names would be
                derived from already-swapped values).
        """
        if self.AUDIT_PROFILE_ACTIVE:
            raise RuntimeError(
                "temperature_profile_names() must be called before any profile is applied"
            )
        tag = self.temperature_tag(temperature)
        rtag = self.replicate_tag(replicate)
        audit_db, audit_bucket = self._audit_names()
        if rtag:
            return f"{audit_db}_{tag}_{rtag}", f"{audit_bucket}-{tag}-{rtag}"
        return f"{audit_db}_{tag}", f"{audit_bucket}-{tag}"

    def apply_temperature_profile(
        self,
        temperature: float,
        top_k: int = 40,
        top_p: float = 1.0,
        seed: Optional[int] = 42,
        replicate: int = 1,
    ) -> None:
        """
        Switch this settings instance to a temperature-sweep profile, in place.

        Same constraints as apply_audit_profile() (call before any client or
        service is constructed). Applies the audit profile (model swap +
        served-model check), then points MongoDB/MinIO at the per-temperature
        destination and sets LLM_SAMPLING_OPTIONS.

        top_k defaults to 40 (Ollama's own default) because the gateway's
        default top_k=1 is greedy decoding: temperature would have no effect.
        At temperature 0 decoding is greedy regardless of top_k/top_p, so a
        T=0 run is equivalent to the existing audit run.

        replicate >= 2 writes a repeat of the run to its own destination
        (<audit_db>_tNNN_rKK), for the repeatability analysis.
        """
        if self.AUDIT_PROFILE_ACTIVE:
            raise RuntimeError("apply_temperature_profile() called after a profile was applied")
        if top_k < 1:
            raise ValueError(f"top_k must be >= 1, got {top_k}")
        if not 0.0 < top_p <= 1.0:
            raise ValueError(f"top_p must be within (0, 1], got {top_p}")

        temp_db, temp_bucket = self.temperature_profile_names(temperature, replicate)
        prod_db, prod_bucket = self.MONGODB_DB_NAME, self.MINIO_BUCKET_NAME
        audit_db, audit_bucket = self._audit_names()
        if temp_db in (prod_db, audit_db) or temp_bucket in (prod_bucket, audit_bucket):
            raise ValueError(
                f"Temperature destination {temp_db}/{temp_bucket} collides with "
                f"the production or audit destination"
            )
        if replicate != 1:
            first_db, first_bucket = self.temperature_profile_names(temperature)
            if temp_db == first_db or temp_bucket == first_bucket:
                raise ValueError(f"Repeat {replicate} would overwrite the original run")

        self.apply_audit_profile()
        self.MONGODB_DB_NAME = temp_db
        self.MINIO_BUCKET_NAME = temp_bucket
        self.LLM_SAMPLING_OPTIONS = {
            "temperature": float(temperature),
            "top_k": int(top_k),
            "top_p": float(top_p),
            "seed": seed,
        }
        logger.info("🌡️  Temperature profile ACTIVE")
        if replicate != 1:
            logger.info(f"   Repeat:   {replicate} (repeatability run)")
        logger.info(f"   Sampling: {self.LLM_SAMPLING_OPTIONS}")
        logger.info(f"   MongoDB:  {audit_db} -> {temp_db}")
        logger.info(f"   MinIO:    {audit_bucket} -> {temp_bucket}")

    def is_production(self) -> bool:
        """Check if running in production environment."""
        return self.ENVIRONMENT.lower() == "production"

    def is_development(self) -> bool:
        """Check if running in development environment."""
        return self.ENVIRONMENT.lower() == "development"

    # ==================== LOGGING CONFIGURATION ====================
    def log_configuration(self) -> None:
        """Log configuration settings (with masked secrets)."""
        logger.info("=" * 60)
        logger.info("📋 Configuration Summary")
        logger.info("=" * 60)

        logger.info(f"Environment: {self.ENVIRONMENT}")

        # API Configuration
        logger.info("🔌 API Configuration:")
        logger.info(f"   Host: {self.API_HOST}")
        logger.info(f"   Port: {self.API_PORT}")
        logger.info(f"   HTTPS: {'Enabled' if self.USE_HTTPS else 'Disabled'}")
        logger.info(f"   Debug: {self.DEBUG}")

        # SSL Configuration
        logger.info("🔐 SSL/TLS Configuration:")
        logger.info(f"   HTTPS Enabled: {self.USE_HTTPS}")
        logger.info(f"   Certificate File: {self.SSL_CERT_FILE}")
        logger.info(f"   Key File: {self.SSL_KEY_FILE}")
        logger.info(f"   Verify Certificates: {self.SSL_VERIFY}")

        # MongoDB Configuration
        logger.info("🗄️  MongoDB Configuration:")
        logger.info(f"   Host: {self.MONGODB_HOST}:{self.MONGODB_PORT}")
        logger.info(f"   Database: {self.MONGODB_DB_NAME}")
        logger.info(f"   Collection: {self.MONGODB_DB_COLLECTION}")
        logger.info(f"   Patient Summary Collection: {self.MONGODB_PATIENT_SUMMARY_COLLECTION}")
        logger.info(f"   Change Stream Watcher: {'Enabled' if self.ENABLE_CHANGE_STREAM_WATCHER else 'Disabled'}")
        logger.info(f"   Auth Source: {self.MONGODB_AUTH_SOURCE}")
        logger.info(f"   Pool Size: {self.MONGODB_POOL_SIZE}")
        logger.info(f"   Max Idle Time: {self.MONGODB_MAX_IDLE_TIME}ms")

        # MinIO Configuration
        logger.info("🪣 MinIO Configuration:")
        logger.info(f"   Endpoint: {self.MINIO_ENDPOINT}")
        logger.info(f"   Bucket: {self.MINIO_BUCKET_NAME}")
        logger.info(f"   Secure: {self.MINIO_SECURE}")
        logger.info(f"   Region: {self.MINIO_REGION}")

        # Qwen Configuration
        logger.info("🤖 Qwen LLM Configuration:")
        logger.info(f"   Service URL: {self.QWEN_SERVICE_URL}")
        logger.info(f"   Model: {self.QWEN_MODEL}")
        logger.info(f"   Compare (audit) Model: {self.QWEN_MODEL_COMPARE or 'not set'}")
        logger.info(f"   Timeout: {self.QWEN_REQUEST_TIMEOUT}s")
        logger.info(f"   Max Retries: {self.QWEN_MAX_RETRIES}")

        # File Upload Configuration
        logger.info("📁 File Upload Configuration:")
        logger.info(f"   Max Size: {self.MAX_FILE_SIZE}MB")
        logger.info(f"   Allowed Extensions: {', '.join(self.ALLOWED_EXTENSIONS)}")

        # CORS Configuration
        logger.info("🌐 CORS Configuration:")
        logger.info(f"   Origins: {', '.join(self.CORS_ORIGINS[:20])}...")
        logger.info(f"   Credentials: {self.CORS_CREDENTIALS}")

        logger.info("=" * 60)


# Create singleton instance
settings = Settings()
