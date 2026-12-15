# Trigger Workflow and Wait

GitHub Action for trigger a workflow from another workflow. The action then waits for a response.

## Inputs

| Input Name           | Required | Default | Description                                                                                            |
| -------------------- | -------- | ------- | ------------------------------------------------------------------------------------------------------ |
| `owner`              | True     | N/A     | Owner of the repository where the workflow is contained.                                               |
| `repo`               | True     | N/A     | Repository where the workflow is contained.                                                            |
| `github_token`       | False    | N/A     | GitHub access token with access to the repository. Give this or the two `app_*` inputs, not both.      |
| `app_client_id`      | False    | N/A     | Client ID of a GitHub App installed on `owner/repo`. Use with `app_private_key`.                       |
| `app_private_key`    | False    | N/A     | PEM private key of that App. Put it under secrets.                                                     |
| `workflow_file_name` | True     | N/A     | File in .github/workflows to run (e.g. 'build.yaml')                                                   |
| `github_user`        | False    | N/A     | GitHub user whose access token is being used to trigger the workflow. Defaults to `<app-slug>[bot]` with App credentials. |
| `ref`                | False    | main    | git reference (e.g. branch, tag, or commit SHA) for the workflow run.                                  |
| `wait_interval`      | False    | 10      | Delay (in seconds) between checks for result of run.                                                   |
| `client_payload`     | False    | `{}`    | Payload to pass to the workflow, must be a JSON string                                                 |
| `propagate_failure`  | False    | `true`  | Fail current job if downstream job fails.                                                              |
| `trigger_workflow`   | False    | `true`  | Trigger the specified workflow.                                                                        |
| `wait_workflow`      | False    | `true`  | Wait for workflow to finish.                                                                           |
| `summarize`          | False    | `false` | Print downstream job URL and ID to workflow job summary.                                               |

## Example

From https://github.com/rapidsai/workflows

```yaml
- uses: rapidsai/shared-actions/trigger-workflow-and-wait@main
  with:
    owner: rapidsai
    repo: rmm
    github_token: ${{ secrets.WORKFLOW_TOKEN }}
    github_user: GPUtester
    workflow_file_name: build.yaml
    ref: ${{ fromJSON(needs.get-run-info.outputs.obj).branch }}
    wait_interval: 120
    client_payload: ${{ toJSON(fromJSON(needs.get-run-info.outputs.obj).payloads.rmm) }}
    propagate_failure: true
    trigger_workflow: true
    wait_workflow: true
```

## Authenticating as a GitHub App

Instead of a personal access token, give the App's client ID and private key:

```yaml
- uses: rapidsai/shared-actions/trigger-workflow-and-wait@main
  with:
    owner: rapidsai
    repo: rmm
    app_client_id: ${{ vars.NIGHTLY_APP_CLIENT_ID }}
    app_private_key: ${{ secrets.NIGHTLY_APP_PRIVATE_KEY }}
    workflow_file_name: build.yaml
    wait_interval: 120
```

The App must be installed on `owner/repo` with read and write access to Actions.
The action mints an installation token narrowed to that one repository and to Actions, and mints a new one when fewer than ten minutes remain.
Installation tokens last one hour, so a token minted once by `actions/create-github-app-token` and passed as `github_token` would expire while waiting on a long build.
Runs dispatched this way are attributed to `<app-slug>[bot]`, which the action uses to find the run it triggered.

## Testing

To test locally:

```shell
INPUT_OWNER="rapidsai" \
INPUT_REPO="rmm" \
INPUT_GITHUB_TOKEN="$(gh auth token)" \
INPUT_GITHUB_USER="GPUtester" \
INPUT_WORKFLOW_FILE_NAME="build.yaml" \
INPUT_REF="main" \
INPUT_WAIT_INTERVAL=10 \
INPUT_CLIENT_PAYLOAD="{
    \"branch\": \"main\",
    \"date\": \"$(date +%Y-%m-%d)\",
    \"sha\": \"$(git ls-remote https://github.com/rapidsai/rmm.git refs/heads/main | cut -f1)\"
}" \
INPUT_PROPAGATE_FAILURE=true \
INPUT_TRIGGER_WORKFLOW=true \
INPUT_WAIT_WORKFLOW=true \
bash entrypoint.sh
```

The authentication tests run with `tests/trigger_workflow_and_wait_auth_test.sh`; they stub `curl` and need GNU `date`, `jq` and `openssl`.

## History

> [!NOTE]
> This action contains NVIDIA-specific commits on top of the archived project `convictional/trigger-workflow-and-wait` [link](https://github.com/convictional/trigger-workflow-and-wait).
> For details, see https://github.com/rapidsai/workflows/issues/118
