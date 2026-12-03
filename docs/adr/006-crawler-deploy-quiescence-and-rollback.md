# ADR-006: Crawler Deploy Quiescence and Rollback

Status: implemented

Date: 2026-07-07

## Context

Crawler deploys update long-running workers, browser workers, exporter, drain,
Redis-backed schedules, Typesense schema state, and local Postgres migrations.
The deploy cannot be treated as a pure zero-downtime process because `sync`
must reseed Redis-backed schedules while processors are not claiming work.

`apps/crawler/deploy.sh` therefore pulls and preflights while the old stack is
still serving, then quiesces every local-Postgres writer plus the exporter,
runs migrations, patches Typesense, runs sync, starts the full stack, and gates
readiness. Earlier deploy incidents showed that failures in the middle of this
sequence can create a dark window if rollback and monitoring are weak.

## Decision

Treat crawler deploys as a bounded quiescence window with explicit rollback and
readiness gates, not as an atomic swap.

The deploy script must:

- use the native Go processing and maintenance image for forward deployment and
  rollback; current retirement removes Python daemon/build fallbacks. Historical
  release evidence may still be verified without executing a Python runtime;
- perform the read-only missing-schedule fleet inspection before writer
  quiescence using the previous immutable Go image and its pre-migration schema.
  The later repair must reopen its own snapshot and revalidate
  ownership and schedule lifecycle; the inspection result is not write authority;
- execute previous-release inspection and rollback sync as standalone native
  maintenance containers with the verified generation's image, required
  credentials and read-only data. Do not use Compose processing-service one-offs,
  which can synthesize links incompatible with host networking. Maintenance
  helpers must not shadow the deployment root or env path used by error/exit traps;
- validate required environment before stopping processors;
- preserve a rollback copy of the env file;
- require Typesense readiness before arming rollback, and pull images and run
  non-mutating preflights before quiescing processors;
- stop workers, browser worker, exporter, and drain before local Postgres
  migrations, Typesense schema patching, or `crawler sync`;
- record a deterministic runtime-contract digest in the committed release, and
  require standalone CSV syncs to match that digest before publishing config;
- commit one release generation that binds the verified runtime environment and
  immutable image identities to the exact applied CSV tree, its canonical
  per-file SHA-256 manifest, host-recomputable data contract, and source
  revision. The data contract is the SHA-256 of that canonical manifest: CI
  derives it from Git blob bytes and every host publication path recomputes it
  from the verified archive or image tree before sync, no-op, or promotion;
- reject an explicitly requested CSV revision unless its complete publishable
  CSV tree matches current `main`, while allowing runtime-only commits to have
  advanced since that revision;
- treat process-cached industry, occupation, seniority, and technology
  taxonomies as part of the runtime contract, so changing any of them requires
  a full image rollout;
- let the full deploy own CSV publication when one push changes both the
  runtime contract and crawler data;
- let a data-only publisher wait for a compatible deploy without holding the
  host mutation lock, then recheck the triggering revision's immutable runtime
  contract after acquiring the lock. If a later full deploy has already
  committed the candidate's exact data contract, finish as a no-op rather than
  waiting for the older runtime to return;
- transfer data-only candidates into run- and revision-specific host paths,
  verify the transferred archive and exact CSV tree on the host, run sync with
  that tree mounted read-only, and atomically select the complete generation
  only after sync succeeds;
- journal the sync-to-pointer-publication seam durably. An interrupted failed
  candidate restores the prior committed tree; an interrupted first-rollout
  bootstrap keeps retrying the exact pre-deploy tree rather than falling back
  to stale CSVs embedded in the legacy image;
- before the first format-v3 deploy, reapply the exact pre-push `main` CSV tree
  from a checkout that contains and ancestry-validates the push event's exact
  `before` commit. Derive the previous runtime contract independently from that
  immutable revision and carry a canonical attestation of its contiguous
  first-parent runtime epoch in the archive. A legacy active generation can be
  promoted only when its marker revision belongs to that epoch, its env and
  success marker agree on the deploy and digest-pinned crawler/browser/shim
  identities, and Compose resolves those exact immutable images. The resulting
  v3 generation records immutable copies of the source Compose/env/success
  evidence (and the format-v2 image override), their digests, and the
  attestation, so its newly added runtime-contract pair remains tied to the
  actual legacy evidence rather than the incoming runtime. A single shared
  verifier reconstructs this binding for the CSV host, full deploy, and Murmur
  deploy paths. Murmur generations preserve the complete verified bridge
  transitively while changing only their own shim-bound evidence, so a later
  failed crawler deploy can still rehydrate the exact pre-transition runtime
  and data;
  promote that verified generation as rollback evidence.
  After that transition, preserve the verified active format-v3 generation as
  the actual live rollback evidence even when later `main` CSVs differ;
- require every format-v3 consumer, including the Murmur carry-forward path,
  to verify regular non-symlink data/runtime evidence and an exact override
  presence/digest contract before using it;
- before bootstrapping a legacy release or changing the active release pointer,
  authenticate and archive the exact active deploy-spec set with an explicit
  present/absent manifest, arm rollback, and only then activate the incoming
  specs. On failure, restore the previous present specs before using the old
  Compose contract, retain a newly introduced bridge verifier until bridged
  data rollback and final release verification finish, and finally delete every
  spec recorded as previously absent. This makes the first verifier rollout
  and its retry recoverable without assuming that old production already has
  files introduced by the incoming release;
- remove consumed candidate archives and prune stale candidate/generation
  residue under the mutation lock. Preserve the active generation, durable
  journal references, explicit rollback target, five newest fully verified v3
  generations, and a 48-hour grace window for staged or crash-interrupted
  work. Corrupt/partial generations do not consume the rollback window, and
  abandoned `.crawler-forward-data-*` image-extraction staging is pruned by the
  same locked routine;
- start the full stack after sync;
- wait for core services to be running or healthy;
- restore the previous env on failure and, if the forward sync began, mount and
  rehydrate the parent rollback process from the reselected prior generation,
  then resync that generation's exact committed CSV tree read-only in the
  previous image before restarting old services. Pre-v3 generations are
  accepted only long enough to bootstrap an exact staged tree; deploy rollback
  never falls back to CSVs embedded in a legacy image.

## Consequences

- Deploy changes need failure-path review as much as happy-path review.
- Schema/runtime protocols can be cut over without old and new writers
  overlapping. The tradeoff is a longer bounded crawler-processing pause;
  Typesense stays available to web reads.
- Monitoring should alert when crawler metrics disappear or exporter freshness
  stalls after a deploy.
- Operators should assume a mid-deploy failure may require checking compose
  state, Redis, exporter freshness, and logs before retrying.
- Future zero-downtime deploy work should preserve the Redis reseed invariant or
  explicitly replace it with an equivalent safe handoff.
- The standalone CSV workflow can publish data-only revisions without an image
  build. It fails closed for stale, missing, extra, deleted, or tampered data
  evidence, mutable live-environment drift, and incompatible runtimes.
- A rollback after sync has begun keeps processors quiesced until the previous
  image has restored its own configuration; a failed restore leaves the old
  workers stopped rather than running against the newer configuration.

## References

- [`apps/crawler/deploy.sh`](../../apps/crawler/deploy.sh)
- [Crawler architecture deploy notes](../03-crawler-architecture.md)
- [Typesense deploy notes](../11-typesense.md)
- [Crawler alert rules](../../apps/crawler/alerts.yaml)
- [Crawler AGENTS operations notes](../../apps/crawler/AGENTS.md)
