# release-candidate-maven

Helpers for one row of a Maven release build (shared-workflows `maven-build-candidate.yaml` and its generated
`maven-build-release.yaml`). Dependency setup (`release-candidate-dependencies`, family `maven`) runs first.

## `operation: install-download-shim`

Some project scripts download an earlier job's Maven build by its GitHub artifact name and expect `pom.xml` and
the unclassified JAR in the returned directory (cuvs `ci/build_lucene.sh` downloads `cuvs-java-cuda<version>`). In
a release row, dependency setup has already unpacked that upstream unit's verified catalog archive into
`MAVEN_LOCAL_REPO`. `downloads` maps an artifact-name prefix to the Maven `group:artifact` to serve from there:

```json
{"cuvs-java-cuda": "com.nvidia.cuvs:cuvs-java"}
```

Every other name goes to the downloader dependency setup installed.

## `operation: package`

Writes `<artifact-name>.tar.gz`, a Maven repository tree (`<group path>/<artifact>/<version>/...`), and
`<artifact-name>.identity.json` (`platform` `<amd64|arm64>-cuda<major>`), and outputs the release-catalog
configuration. `package` says where the build left its output:

| Source | Fields | Used for |
| --- | --- | --- |
| `directory` | `directory` (relative; `*` must match one directory), `coordinate`, `pom` (`{version}` allowed), optional `primary: classifier` | cuvs-java `java/cuvs-java/target`; cudf `output_jars/*` with its classifier JAR also as the primary JAR |
| `local-repository` | `group`, `identity` | cuvs-lucene: every module the build installed into `MAVEN_LOCAL_REPO` |

Every file must carry the train's frozen version (`version`); a `-SNAPSHOT` build fails here. Archives are
reproducible: sorted explicit members, no `.` root member, fixed owners and times.

Maven Central refuses a published file without a `.md5` and a `.sha1` beside it, so the archive carries both (the bare
hex digest) for every JAR and POM. They are computed from the packed bytes; checksum files the build left are dropped.
Signatures come later, from the release file's signing job, and need no checksums.
