# Test environment for the integration: Python 3.14 and the HA test harness.
FROM python:3.14-slim
# habluetooth comes in unpinned (through home-assistant-bluetooth), and the
# harness patches habluetooth.util.recover_adapter, which later releases drop.
RUN pip install --no-cache-dir pytest-homeassistant-custom-component==0.13.375 \
        PyTurboJPEG==1.8.3 habluetooth==7.2.2 dkimpy==1.1.8
WORKDIR /src
