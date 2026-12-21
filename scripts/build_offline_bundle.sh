#!/bin/sh
# Build an offline install bundle on an internet-connected machine, then carry
# qc-tracker-offline.tar.gz to the hospital server (USB / approved transfer).
set -e
mkdir -p wheels
pip download -r requirements.txt -d wheels --only-binary=:all: --platform manylinux2014_x86_64 --python-version 3.12
docker build -t qc-tracker:latest .
docker save qc-tracker:latest | gzip > qc-tracker-image.tar.gz
tar czf qc-tracker-offline.tar.gz qc-tracker-image.tar.gz docker-compose.yml config README.md
echo "On the server: tar xzf qc-tracker-offline.tar.gz && gunzip -c qc-tracker-image.tar.gz | docker load && docker compose up -d"
