#!/bin/bash
# usage: down.sh <stack> <image> <sub> <api-port>  : stops the stack and deletes its volumes and secrets
cd "$(dirname "$0")"
S=$1; IMAGE=$2; SUB=$3; AP=$4
set -a; . ./secrets-$S.env; set +a
export STACK=$S IMAGE SUB APORT=$AP A2PORT=$((AP+1)) PYPORT=$((AP+5)) MPPORT=$((AP+7))
docker compose -f compose.yml --profile two down -v
shred -u secrets-$S.env; rm -f extra-$S.env
