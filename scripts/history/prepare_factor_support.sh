#!/usr/bin/env bash
# Build optional PyTables modules for the Galaxy 3.14 SDK without replacing its
# NumPy, pandas, requests, pydantic or other shared dependencies.
set -euo pipefail
umask 077
target=${1:?Supply an unused output directory}
mkdir -m 700 "$target"
uv pip install --python 3.14 --target "$target" --only-binary :all: --no-deps --link-mode copy \
  tables==3.11.1 blosc2==4.17.0 numexpr==2.14.2 py-cpuinfo==9.0.0 ndindex==1.10.1 \
  msgpack==1.2.4 threadpoolctl==3.8.0 httpx==0.29.0 httpcore==1.0.9 anyio==4.16.0 \
  h11==0.16.0 h2==4.4.1 hpack==4.2.0 hyperframe==6.1.0 rich==15.0.0 \
  markdown-it-py==4.4.0 mdurl==0.1.2 pygments==2.21.0
