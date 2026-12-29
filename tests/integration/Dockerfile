# Test environment for the integration: Python 3.14 and the HA test harness.
FROM python:3.14-slim
# The harness's releases carry the version of Home Assistant they are for. Home
# Assistant pins its dependencies in a constraints file, not in its package
# metadata, so without it pip can install releases it doesn't support.
RUN pip install --no-cache-dir --no-deps pytest-homeassistant \
    && ha_version="$(python -c 'from importlib.metadata import version; print(version("pytest-homeassistant"))')" \
    && pip install --no-cache-dir pytest-homeassistant pytest-timeout==2.4.0 PyTurboJPEG dkimpy==1.1.8 \
        -c "https://raw.githubusercontent.com/home-assistant/core/${ha_version}/homeassistant/package_constraints.txt"
WORKDIR /src
