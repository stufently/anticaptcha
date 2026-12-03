"""Configuration settings for anticaptcha service"""
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings
from pathlib import Path
from typing import Optional


class Settings(BaseSettings):
    """Application settings"""

    # Database
    database_path: str = "data/anticaptcha.db"

    # API
    api_prefix: str = "/api/v1"
    admin_token: Optional[str] = None  # Admin token for bootstrap

    # Worker
    worker_poll_interval: int = 1  # seconds
    max_retries: int = 3
    workers_count: int = 4
    task_timeout: float = 120  # seconds per solve; on timeout the task fails

    # Liveness: the worker touches this file from its event loop, a probe
    # checks its age (python -m workers.heartbeat --check --max-age N)
    worker_heartbeat_file: str = "/tmp/worker-heartbeat"
    worker_heartbeat_interval: float = 10.0

    # Max HTTP request body; larger requests get 413 before the body is read
    max_body_bytes: int = 5 * 1024 * 1024

    # Client image limits, checked from the header before any pixel decode:
    # a 20000x20000 PNG is ~1.2 MB on the wire but ~4 GB in memory
    max_image_pixels: int = 4_000_000
    max_image_side: int = 4096

    # Quota: how many pending/processing tasks one API key may hold at once
    # (0 = no limit). Read from settings per request, never cached. Negative is
    # rejected: the quota only applies `if limit > 0`, so -1 would silently
    # switch the limit off instead of being read as "zero slots".
    max_active_tasks_per_key: int = Field(20, ge=0)

    # Retention cleanup (workers/cleanup.py). input_data is up to 5 MB of base64
    # per task and the volume is small, so finished tasks lose their input long
    # before the row itself is deleted. Negative retentions are rejected: the
    # purge boundary `now - retention` would land in the FUTURE and delete tasks
    # created after it. A zero interval is rejected too: maybe_cleanup compares
    # `now - last < cleanup_interval_seconds`, so 0 would clean on every poll.
    cleanup_interval_seconds: int = Field(600, ge=1)
    input_retention_hours: float = Field(1, ge=0)
    task_retention_days: float = Field(7, ge=0)

    # ML Models
    models_dir: str = "models"
    yolo_model: str = "yolov8n-cls.pt"

    # Browser
    headless: bool = True
    browser_timeout: int = 30  # seconds
    # Locale of every browser page: navigator.language(s) and the HTTP
    # Accept-Language header (headless Chromium sends none on its own).
    # "en-US" -> Accept-Language "en-US,en;q=0.9", navigator.languages
    # ["en-US", "en"], as a desktop Chrome with that UI language does.
    browser_locale: str = Field("en-US", pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")

    # Logging
    log_level: str = "INFO"

    # Vision LLM: backends tried in this order (qwen, claude, codex); a backend
    # without its CLI or credential is skipped, an empty list disables vision
    vision_backends: str = "qwen,claude,codex"
    vision_model: str = "qwen3.7-plus"  # qwen on the Alibaba Token Plan
    # hCaptcha needs a model that places points on objects (qwen3.7-plus
    # misses them); reCAPTCHA and SmartCaptcha stay on vision_model
    hcaptcha_vision_model: str = "qwen4-max"
    bailian_api_key: Optional[str] = None  # or BAILIAN_TOKEN_PLAN_API_KEY
    claude_vision_model: str = "sonnet"
    codex_vision_model: str = ""  # empty: the codex CLI default
    vision_timeout: float = Field(90.0, gt=0, le=600)  # seconds per backend call

    @field_validator("vision_backends")
    @classmethod
    def _check_vision_backends(cls, value: str) -> str:
        from workers.classifiers.vision_backends import parse_backend_list
        return ",".join(parse_backend_list(value))

    class Config:
        env_file = ".env"
        env_prefix = "ANTICAPTCHA_"


settings = Settings()