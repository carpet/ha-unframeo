#!/bin/sh
# Run a test suite in its container: tests/run.sh app [pytest args]
set -eu
cd "$(dirname "$0")/.."
suite=$1; shift
case "$suite" in
  app)
    docker build -q -t ha-unframeo-apptest -f tests/app/Dockerfile . >/dev/null
    exec docker run --rm --entrypoint "" -v "$PWD:/src:ro" -e PYTHONDONTWRITEBYTECODE=1 \
      -w /src/tests/app ha-unframeo-apptest \
      python -m pytest -p no:cacheprovider -q "$@" ;;
  integration)
    docker build -q -t ha-unframeo-inttest -f tests/integration/Dockerfile . >/dev/null
    exec docker run --rm --entrypoint "" -v "$PWD:/src:ro" -e PYTHONDONTWRITEBYTECODE=1 \
      -w /src ha-unframeo-inttest \
      python -m pytest -p no:cacheprovider -q --timeout 60 tests/integration "$@" ;;
  lint)
    docker build -q -t ha-unframeo-apptest -f tests/app/Dockerfile . >/dev/null
    exec docker run --rm --entrypoint "" -v "$PWD:/src:ro" -w /src ha-unframeo-apptest \
      sh -c 'ruff check --no-cache . && ruff format --no-cache --check .' ;;
  *) echo "usage: $0 app|integration|lint [pytest args]" >&2; exit 2 ;;
esac
