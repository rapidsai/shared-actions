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

Set `unit-id` when the train's release unit name differs from the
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
`RAPIDS_RELEASE_CANDIDATE_CONDA_CHANNEL`; callers should not add public RAPIDS channels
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
