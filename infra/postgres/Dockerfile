# NEMESIS datastore: one Postgres holding relational + geospatial + vector +
# the append-only event log (Blueprint §7.3 — one backup strategy, one
# connection pool, one thing that can fail).
#
# Postgres 17 / PostGIS 3.6 / pgvector 0.8+. pgvector 0.8 matters on a 16GB
# machine specifically: it adds iterative index scans (correct results when a
# filtered HNSW search under-returns) and `halfvec`, which halves index memory
# for the 512-dim CLIP column.
#
# THE TAG CARRIES A DEBIAN RELEASE, AND THAT IS WHY THIS LINE MOVED. The
# `17-3.5` tag is built on Debian 11 (bullseye), and apt.postgresql.org has
# since dropped bullseye: `apt-get update` below returns 404 for
# `bullseye-pgdg`, so the `RUN` fails and this image cannot be built at all.
# Nothing in the repository changed — the upstream repository did. Every job
# that needs a datastore (`tests · coverage`, `migrations · reversibility`,
# `stack · boot & probes`) failed on a cold runner while a laptop holding the
# cached layer stayed green, which is the worst shape a break can take.
# `17-3.6` is Debian 13 (trixie) with a live `trixie-pgdg`. Pin the Debian
# release in mind, not just the Postgres one, when this moves again.
#
# PostGIS went 3.5.2 -> 3.6.x with it. A volume initialised under 3.5 keeps the
# old extension until somebody runs `ALTER EXTENSION postgis UPDATE;` — CI
# always starts empty, so this only affects existing local volumes.
FROM postgis/postgis:17-3.6

RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-17-pgvector \
    && rm -rf /var/lib/apt/lists/*
