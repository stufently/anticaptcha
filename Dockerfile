FROM python:3.11-slim

# Worker/API logs must reach `docker logs` / kubectl logs without buffering
ENV PYTHONUNBUFFERED=1

# Set working directory
WORKDIR /app

# Install system dependencies + Node.js for qw2
RUN apt-get update && apt-get install -y \
    wget \
    curl \
    gnupg \
    ca-certificates \
    fonts-liberation \
    libasound2 \
    libatk-bridge2.0-0 \
    libatk1.0-0 \
    libatspi2.0-0 \
    libcups2 \
    libdbus-1-3 \
    libdrm2 \
    libgbm1 \
    libgtk-3-0 \
    libnspr4 \
    libnss3 \
    libwayland-client0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxkbcommon0 \
    libxrandr2 \
    xdg-utils \
    libgl1 \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

# Install Qwen Code CLI globally
RUN npm install -g @qwen-code/qwen-code@0.27.1

# Copy requirements
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Install Qwen Code SDK for Vision LLM
RUN pip install --no-cache-dir qwen-code-sdk==0.1.0rc0

# Exactly one OpenCV distribution. ultralytics requires `opencv-python`
# (opencv-python!=4.13.0.90,>=4.7.0) and easyocr requires `opencv-python-headless`,
# and both install into the same `cv2/` — so the cv2 that gets imported is not
# necessarily the pinned one. Uninstalling alone leaves `cv2/` broken (the files are
# shared), hence the forced reinstall of the headless pin, whose version is read from
# requirements.txt instead of being repeated here.
# `pip check` now reports "ultralytics requires opencv-python, which is not
# installed": expected and accepted — ultralytics only needs an importable cv2, and
# the headless build provides it.
RUN pip uninstall -y opencv-python && \
    pip install --no-cache-dir --force-reinstall --no-deps \
      "$(grep -E '^opencv-python-headless==' requirements.txt)"

# YOLO checkpoints: torch.load(weights_only=True) + allow-list instead of full pickle
ENV ULTRALYTICS_SAFE_LOAD=1

# ultralytics patches PIL.Image.open and, on ANY failure to open an image, tries to
# `pip install pi-heif` at runtime — from uid 1000 inside the worker, during a request.
# HEIF is not a client format we accept (ALLOWED_IMAGE_FORMATS: PNG/JPEG/WEBP/BMP), so
# the auto-install is switched off rather than satisfied: pi-heif is NOT added to the
# image. The bypass of that patch lives in workers/solvers/image_text.py::_open_header
# and depends on the pinned ultralytics (ultralytics.utils.patches._image_open).
ENV YOLO_AUTOINSTALL=false

# Install Playwright browsers to a global location
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install chromium

# Pre-download EasyOCR models (outside /app/data to avoid PVC override).
# No explicit directories: easyocr derives model/ and user_network/ from
# EASYOCR_MODULE_PATH, the same way the runtime Reader does (download disabled
# there). The check fails the build if the layout ever diverges.
ENV EASYOCR_MODULE_PATH=/app/easyocr_models
RUN python -c "import easyocr; easyocr.Reader(['en'], gpu=False, quantize=False)" && \
    python -c "import easyocr; easyocr.Reader(['en'], gpu=False, download_enabled=False, quantize=False)" && \
    test -f "$EASYOCR_MODULE_PATH/model/craft_mlt_25k.pth" && \
    test -f "$EASYOCR_MODULE_PATH/model/english_g2.pth" && \
    test -d "$EASYOCR_MODULE_PATH/user_network"

# Create directories
# Ultralytics settings base dir (it appends "Ultralytics/" itself); without a
# writable one it warns and falls back to /tmp
ENV YOLO_CONFIG_DIR=/home/anticaptcha/.config
RUN mkdir -p /app/data /app/models /home/anticaptcha/.qwen "$YOLO_CONFIG_DIR"

# Download YOLO models from official releases, verified by SHA256
RUN wget -q https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8n.pt -O /app/models/yolov8n.pt && \
    wget -q https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8s.pt -O /app/models/yolov8s.pt && \
    printf '%s  %s\n' \
      f59b3d833e2ff32e194b5bb8e08d211dc7c5bdf144b90d2c8412c47ccfc83b36 /app/models/yolov8n.pt \
      1f47a78bf100391c2a140b7ac73a1caae18c32779be7d310658112f7ac9aa78a /app/models/yolov8s.pt \
      | sha256sum -c -

# qwen settings for the vision LLM (Alibaba Token Plan, key from BAILIAN_TOKEN_PLAN_API_KEY)
COPY config/qwen/settings.json /home/anticaptcha/.qwen/settings.json

# Copy application code (filtered by .dockerignore)
COPY app/ ./app/
COPY workers/ ./workers/
COPY init_db.py run_worker.py ./

# Create non-root user
RUN useradd -m -u 1000 -s /bin/bash anticaptcha && \
    chown -R anticaptcha:anticaptcha /app /ms-playwright /home/anticaptcha

# Set HOME for qwen
ENV HOME=/home/anticaptcha

# Switch to non-root user
USER anticaptcha

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Default command (can be overridden)
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]