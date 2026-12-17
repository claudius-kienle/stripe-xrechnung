#!/usr/bin/env bash
# Downloads the official KoSIT validator and the XRechnung validation configuration into .validator/.
set -euo pipefail
VALIDATOR_VERSION="1.6.3"
CONFIG_TAG="v2026-08-31"
CONFIG_ZIP="xrechnung-3.0.2-validator-configuration-2026-08-31.zip"

dir="$(cd "$(dirname "$0")/.." && pwd)/.validator"
mkdir -p "$dir"
cd "$dir"
if [ ! -f validator.jar ]; then
  curl -sSfL -o validator.jar \
    "https://github.com/itplr-kosit/validator/releases/download/v${VALIDATOR_VERSION}/validator-${VALIDATOR_VERSION}-standalone.jar"
fi
if [ ! -f config/scenarios.xml ]; then
  curl -sSfL -o config.zip \
    "https://github.com/itplr-kosit/validator-configuration-xrechnung/releases/download/${CONFIG_TAG}/${CONFIG_ZIP}"
  rm -rf config && mkdir config && (cd config && unzip -q ../config.zip) && rm config.zip
fi
echo "$dir"
