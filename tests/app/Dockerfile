# Test environment for the app: the app's own base image and aiohttp pin.
ARG BUILD_FROM=ghcr.io/home-assistant/base-python:3.14-alpine3.23-2026.11.1
FROM ${BUILD_FROM}
COPY unframeo/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
        pytest==9.0.2 pytest-asyncio==1.3.0 pytest-aiohttp==1.1.0 ruff==0.14.10
WORKDIR /src
