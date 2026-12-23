# syntax=docker/dockerfile:1.7
#
# Two build targets from one file:
#   INSTALL_ML=false  -> api / worker-io / beat   (~250MB, seconds to rebuild)
#   INSTALL_ML=true   -> worker-ml                (~1.2GB, holds torch)
#
# torch is pinned to the CPU wheel index on purpose. The RTX 5060 is Blackwell
# (sm_120), unsupported by stable CUDA 12.4 wheels, and its 8GB of VRAM is
# reserved for Ollama (§12.4). §27.1 budgets CLIP as CPU-bound at demo scale.

# Debian 13 (trixie), not 12 (bookworm). The Python is the same 3.12; what moved
# is the OS underneath it. Bookworm is oldstable: Debian's security team marks a
# growing share of its CVEs `no-dsa`/`ignored` there rather than backporting,
# and the image scan fails on those with no update that could ever clear them.
# Same move, and the same Debian release, as infra/postgres/Dockerfile.
FROM python:3.12-slim-trixie AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

ARG INSTALL_ML=false

# `apt-get upgrade` because the python image is rebuilt on CPython releases,
# not on Debian security releases: between the two, the base layer ships an
# openssl or glibc that trixie-security has already patched, and the image scan
# — correctly — fails on it. Upgrading here takes the patched packages at build
# time instead of waiting on the upstream image.
#
# The GL stack is the ml image's alone. libgl/libglib come from opencv
# (transitive via mediapipe); libegl/libgles are required by MediaPipe 1.x's
# Tasks runtime, which links its GPU delegate at load time even when inference
# runs on CPU — without them the face detector fails with "libEGL.so.1: cannot
# open shared object file" only at first use, well after the image builds. The
# api image installs no mediapipe, so it gets none of it: libgl1 alone drags in
# mesa, libx11 and libxml2, each with open CVEs and no caller in that image.
# glib is `libglib2.0-0t64` on trixie (the 64-bit time_t transition renamed it).
#
# No `libpq5`. `psycopg[binary]` brings its own libpq and asyncpg speaks the
# protocol itself, so nothing in the image ever linked the system one — and it
# was the only package pulling in krb5, LDAP and SASL, which arrive with open
# CVEs and no caller.
#
# Perl goes last. `perl-base` is in every Debian image because packages' install
# scripts are written in it, and those are the only thing here that runs it: once
# nothing more will be installed it is an interpreter with open critical CVEs and
# no caller. dpkg marks it `Essential`, hence the force flags. Whatever needs apt
# goes above that line.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        procps \
    && if [ "$INSTALL_ML" = "true" ]; then \
        apt-get install -y --no-install-recommends \
            libgl1 \
            libglib2.0-0t64 \
            libegl1 \
            libgles2 ; \
    fi \
    && rm -rf /var/lib/apt/lists/* \
    && dpkg --purge --force-remove-essential --force-depends perl-base

COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/uv

WORKDIR /app

# Dependency layer, cached independently of source so editing a module does not
# re-resolve the tree.
#
# FROM THE LOCK, NOT FROM pyproject.toml. Installing the floors meant the
# version set was whatever PyPI happened to hold the day this layer last missed
# the cache, so the image the suite passes in and the image a rebuild produces
# were not the same image — and nobody would find out until a rebuild. The two
# locks are hash-pinned; --require-hashes turns a substituted artefact into a
# failed build rather than a surprise. Regenerate them with:
#
#   uv pip compile pyproject.toml --python-version 3.12 --generate-hashes \
#       -o requirements.lock.txt
#   uv pip compile pyproject.toml --extra dev --python-version 3.12 \
#       --generate-hashes -o requirements-dev.lock.txt
#
# Without --upgrade those keep every pin they can, so adding one dependency
# does not quietly move the other seventy-four.
COPY pyproject.toml requirements.lock.txt requirements-dev.lock.txt ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system --no-cache-dir --require-hashes -r requirements.lock.txt

# Extras are resolved from pyproject.toml rather than restated here. A
# duplicated dependency list is a second source of truth that drifts silently —
# the first symptom is a test importing a package the image never installed.
#
# The ml extra is deliberately NOT locked. torch comes from the CPU wheel index,
# whose artefacts a cross-platform hash-pinned lock cannot express, and nothing
# in the request path imports it (§9.4). The cost is that worker-ml's version
# set still moves on rebuild; the suite does not run in that image, and the
# supply-chain job scans whatever it produces. (INSTALL_ML is declared at the
# top of the stage, where the apt layer needs it too.)
#
# `--upgrade-package setuptools` on the second install: torch declares a bare
# `setuptools` dependency on 3.12, and the first install can only satisfy it
# from the CPU index, which mirrors a stale setuptools (78.1.0) vendoring a
# vulnerable `wheel` and `jaraco.context`. Already satisfied, the second install
# would leave it there; the flag lets it take the current release from PyPI.
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$INSTALL_ML" = "true" ]; then \
        uv pip install --system --no-cache-dir \
            --index-url https://download.pytorch.org/whl/cpu \
            "torch>=2.5.0" && \
        uv pip install --system --no-cache-dir \
            --extra-index-url https://download.pytorch.org/whl/cpu \
            --index-strategy unsafe-best-match \
            --upgrade-package setuptools \
            -r pyproject.toml --extra ml ; \
    fi

ARG INSTALL_DEV=false
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$INSTALL_DEV" = "true" ]; then \
        uv pip install --system --no-cache-dir --require-hashes \
            -r requirements-dev.lock.txt ; \
    fi

COPY . .

# Non-root. The volume mount points are chowned so uploads and model weights
# remain writable without granting broad filesystem access.
RUN useradd --create-home --uid 10001 nemesis \
    && mkdir -p /data/uploads /models \
    && chown -R nemesis:nemesis /app /data /models
USER nemesis

ENV HF_HOME=/models/hf \
    TORCH_HOME=/models/torch \
    XDG_CACHE_HOME=/models/cache

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=25s --retries=4 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status==200 else 1)"

CMD ["uvicorn", "nemesis.main:app", "--host", "0.0.0.0", "--port", "8000"]
