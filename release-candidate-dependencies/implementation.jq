# Validators for a release train's build implementation (tooling) commits and repositories, shared by
# release-candidate-dependencies/setup.sh and release-catalog/upload-candidate-s3.sh. Each takes its object as input,
# returns it when valid and raises otherwise. Use: jq -L <this directory> 'include "implementation"; ...'.

def implementation_revisions:
  . as $revisions
  | if ($revisions | type) != "object" then error("build implementation revisions must be an object")
    elif (["gha-tools", "shared-actions", "shared-workflows"] | all(.[]; . as $name | $revisions | has($name))) | not
      then error("missing required build implementation revision")
    elif ($revisions | all(to_entries[]; (.key | type) == "string" and (.value | type) == "string" and (.value | test("^[0-9a-f]{40}$"))))
      then $revisions
    else error("invalid build implementation revision")
    end;

def implementation_repositories:
  . as $repositories
  | if ($repositories | type) != "object" then error("build implementation repositories must be an object")
    elif (["gha-tools", "shared-actions", "shared-workflows"] | sort) != ($repositories | keys | sort)
      then error("build implementation repositories must name exactly the supported tools")
    elif ($repositories | all(to_entries[];
      (.key | type) == "string"
      and (.value | type) == "string"
      and (.value | test("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"))))
      and ($repositories["gha-tools"] | endswith("/gha-tools"))
      and ($repositories["shared-actions"] | endswith("/shared-actions"))
      and ($repositories["shared-workflows"] | endswith("/shared-workflows"))
      then $repositories
    else error("invalid build implementation repository")
    end;
