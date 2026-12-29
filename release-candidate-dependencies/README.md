# Release-candidate dependency resolver

This composite action materializes only build dependencies declared by the
immutable release train and recorded by the corresponding candidate catalogs.
It checks the train digest, producer run binding, canonical artifact index, and
artifact bytes before exposing package files to the caller.

`artifact-family` selects the target release unit. `conda` and `wheel` resolve
their same-family dependencies; `maven` resolves declared Maven dependencies
into a private local Maven repository. `docs` and `container` resolve only
declared Conda and Maven dependencies. Docs and container targets do not need a
repository Conda build lock because they are consumers rather than Conda
package builds.

Set `candidate-unit-id` when the train's release unit name differs from the
repository name (for example, a Java package built in the `cudf` repository
may use `maven:cudf-java`). The resolver verifies that the ID uses the chosen
family and exists in the frozen train.

The action defaults `implementation-mode` to `reusable`, which verifies that
the caller is running through the exact frozen `shared-workflows` revision.
Set `implementation-mode: direct` only when a producer workflow invokes this
action itself rather than using the reusable workflow. Direct mode still
verifies the exact frozen `shared-actions` repository and revision, train
membership, and selected source/run bindings; it skips only the
`shared-workflows` caller-revision assertion.

Set `train-inputs-only: 'true'` in a job that publishes from the train but
builds and installs nothing, such as docker's multiarch manifest job. The
action then verifies the train and the `shared-actions` revision, writes the
unit's source and build input records, and exports only what the catalog
upload needs: the implementation revisions and repositories, the gha-tools
revision and those two records. It stages no packages, and it refuses `arch`,
`cuda-version`, `python-version`, a Conda channel and every row input, because
such a job has no matrix row.

A train-generated run executes in another repository (release-tracking) while
building a producer's commit. Such a run sets `producer-repository` to the
producer's `owner/name` and `producer-sha` to the full producer commit it
checked out. Same-run catalogs are then matched against that commit, not the
run's own `GITHUB_SHA`. The two inputs are supplied together or not at all;
a run inside the producer repository leaves both empty and uses `GITHUB_SHA`.

A train may reuse another train's outputs, for example CI images from an
earlier complete run. The reused reference sits in the current train, but its
catalog bundle stays in the earlier train, beside that run's provenance, and the
reference records that train in `reuse.source_train_sha256`.
`catalog-bundle-key.sh` accepts such a bundle only at exactly the reference's own
`<repository>/<run>.<attempt>/<digest>/` location in that earlier train, and only
when the current train owns the reference. Every other bundle must sit under the
current train.

A build row may reuse one artifact from an earlier complete run instead of
building it. It then writes
`<repository>/reuse-bindings/<this run>/<artifact>.json` in the current train,
naming the source run, attempt and build input digest. Dependency setup and the
same-run downloader (`reference-binding.sh`) consume such a reused reference
only when:

- that binding names it exactly;
- the source run left a completion record
  (`completions/<run>.<attempt>.json`, written by the release file's verify job
  under the controller role) from the same or a later attempt.

A binding that names a run without such a record fails the build. So does an
artifact that is both reused and built in one run. References from the
repository's bound run work as before.

A row's reuse key covers everything that decides its output: the producer
commit, the row (unit, family, arch, CUDA, Python), the release entrypoint and
the release file's static `with:` values for its job (`row-identity`), the
train's tooling, its build inputs (`row_key_inputs.py`, including the train's
release version and frozen package version maps the row's packages are stamped
from, so a train that changes only versions rebuilds), the upstream packages
it installs (`upstream_selection.py`, by their catalog sha256, which setup
checks every download against) and its runtime image. Nothing bound to one run
or one train is in it.

A package row's key holds the lock records it can read, not the digest of the
train's whole locks receipt (`row_key_inputs.py row-locks`): the bootstrap tool
packages, its repository's Conda build and host locks for its platform and CUDA
version (Conda rows), and its wheel lock (wheel rows, and Maven rows with a
Python). Relocking a train keeps a row's key unless one of those records
changed. Setup passes the sections it actually read and fails if the row's
family does not cover one; the reuse plan reads the train's staged receipt and
checks it against the train's digest before computing the same records.

A rapidsai/docker image row (`container:rapids-docker`) runs in no candidate image: it is built on the runner from
the train's conda packages and the frozen `integration` source. Such a row passes its matrix row as `row-matrix`
and is keyed from that row, the producer commit, its build, the train's tooling, its build inputs (which must name
the frozen `integration`, `dependency-file-generator` and `rapids-metadata` sources) and the conda packages it
installs. A row without a matrix row, or a train that records none of those inputs, is an error rather than a key
that ignores them; `row-matrix` is refused for every other row.

After a hit, `candidate-row-reuse --fetch-payloads <pattern>... --into <dir>` copies the reused artifacts' payloads
whose file names match (plain names, no directory part) into `<dir>`, each checked against the checksum the earlier
run's artifact index recorded. A docker image row uses it to recover its image record, so the job that assembles
the multi-arch index reads the same record whether the row built or was reused.

The `candidate-reuse-plan` action decides every package row of a release run
before any build job starts, with the same modules, so it computes the same
keys. It binds the rows an earlier complete run can supply and outputs each
job's matrix of rows that must build. A job is decided only when every job it
needs was reused in full; otherwise its rows build, and each row's own reuse
check can still reuse it once its upstream finished.

For a row that builds, the plan's summary names every input that differs from
the newest earlier build of the row, whether or not that build's run completed,
in reading order (tooling, CI image, base images, upstream, source, the row's
own lock records, then build inputs and release-file settings), and the run it
compares with. If that build had the same inputs but could not be reused, the
newest completed build is the comparison and both runs are named. A row whose
CI image or upstream row builds in this run names its own changes first, then
that image or row, comparing without the inputs it can't know yet.

The same decision can be made when the train is planned, before its release
run (`reuse_plan.py --mode train`, run by Create/Update Train at the train's
shared-actions commit). It writes nothing but the plan:
`<train prefix>/<train>/reuse-plans/<planning run>-<attempt>.json`, each row's
decision with, for a hit, its key, key record, earlier run and references. The
release run then uses the action with `mode: apply`: it takes the train's
newest plan, requires it to be for exactly the release file's manifest, and
re-checks every hit against the store (completion record, checksums, object
versions, same-run inputs against this run's bindings, wave by wave) before
binding it. Keys are not computed again. A hit that no longer holds stops the
run; Create/Update Train plans again.

A patch train (one with a `patch` record) rebuilds only the repositories it
patches. For every other repository the plan binds all of the base train's
artifacts at once (`carry_base.py`), because a key holds the train's version
map, which a patch changes. It takes the newest completed run of the base whose
catalogs hold exactly the files the train lists in `patch.carried_artifacts`,
checks every payload against its artifact index, and only then writes the
references and bindings. Every job of those repositories is in `reused-jobs`,
including the manifest's `whole_jobs`: builds whose rows this plan does not
decide (the CI image indexes, rapidsai/docker's images). A missing, unapproved
or changed file, or a manifest without `whole_jobs`, stops the run; a carried
repository is never rebuilt instead. `mode: apply` refuses a patch train.

CMake never downloads rapids-cmake in a candidate build. Create/Update Train runs
`stage-rapids-cmake.sh` once per train: it fetches the train's pinned commit with
git (retried), checks it, and stores a reproducible tarball at
`<train prefix>/<train>/build-tools/rapids-cmake/<sha>.tar.gz`. Setup's
`prepare-rapids-cmake.sh` extracts it for the row and every CMake configure gets
`-DFETCHCONTENT_SOURCE_DIR_RAPIDS-CMAKE=<that tree>` beside `-Drapids-cmake-sha`
(the CMake wrapper, recipe scripts, scikit-build defines and the lock packages'
activation). A release-file row (one with `row-entrypoint`) fails without the
staged tarball; other rows fall back to GitHub's archive, downloaded with retries.

For `maven`, the action extracts verified tar.gz Maven repository archives into
`MAVEN_LOCAL_REPO` and appends that path to `MAVEN_OPTS`. For docs and container
jobs, set `prepare-conda-channel: true` to build a job-local Conda channel from
the exact selected package files. The action exports its path as
`RAPIDS_CANDIDATE_CONDA_CHANNEL`; callers should not add public RAPIDS channels
as fallbacks.

The action also exposes immutable planning metadata for callers that need to
materialize a train-owned source in a container:

- `RAPIDS_RELEASE_CANDIDATE_TRAIN_FILE` is the verified release-train JSON.
- `RELEASE_CANDIDATE_SOURCE_MANIFEST` points to a validated JSON file with
  matching `source_revisions` and `github_repositories` maps. Every revision is
  a full commit SHA.
- `RAPIDS_RELEASE_CANDIDATE_UNIT_VERSIONS` contains the frozen family and
  unit-specific package version maps from `version_contract`.
- `RAPIDS_RELEASE_CANDIDATE_VERSION` is the train's YY.MM release version;
  `RAPIDS_RELEASE_CANDIDATE_UNIT_VERSION` is the selected unit's exact frozen
  package version when the unit declares one.
- For wheel jobs, the resolver writes a separate CMake source-version override
  from the matching frozen Conda unit version (or the frozen Conda family
  version). This keeps RAPIDS CMake's padded source version distinct from the
  Python wheel's normalized wheel version; project-specific Conda overrides,
  such as rapids-logger's `0.3.0`, remain intact.
- UCXX has its own version and needs no special handling: its train freezes
  `0.53.00` for Conda and `0.53.0` for wheels, as `26.12.00` and `26.12.0` for
  the other projects. The wheel build writes the Conda version to `VERSION`, and
  the build backend normalizes it. Collection refuses a package whose version
  is not the frozen one.

Source repositories that are not represented by the frozen train are not
available through these mappings. Callers must fail closed instead of cloning
mutable branches or using public nightly packages to fill a missing train
input.

Downstream jobs may pass `image-preflight-file`, `consumer-id`, and
`runtime-image-reference` together to bind the controller's selected CI image
to the producer's BuildInput. The reference must be the exact
`repository@sha256:<runnable-manifest-digest>` used by the job; a mutable tag is
rejected. The extension records the controller preflight and consumption receipt
digests, frozen consumer unit/source, image identity, and runnable manifest
digest. With all three inputs omitted, the existing BuildInput stays unchanged.

The helper checks canonical hashes and binds the supplied document to the
current train, producer source, consumer, matrix, and runtime image. Those
checks do not authenticate who supplied the document. Deployment must obtain
the preflight through a controller-authenticated, access-controlled transfer;
the producer workflow must not be allowed to forge or replace it.
