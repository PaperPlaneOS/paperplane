# A test tool for tests/behaviour/test_xfer.py class WebKit, never shipped: Playwright's WebKit (the engine
# of Safari) and its Python package, at the version the image's browsers were built for.
FROM mcr.microsoft.com/playwright/python@sha256:acc6300abda1a16dba3a0d39583c8be53e619a3f23d4a0eeeb8de0a9275c47ac
RUN pip install --no-cache-dir --break-system-packages playwright==1.48.0
