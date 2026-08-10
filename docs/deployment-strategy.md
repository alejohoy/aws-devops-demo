# Deployment strategy

This document describes the stage flow of the CI_CD_Pipeline, the promotion procedure from the `dev` Environment to the `prod` Environment and the rollback procedures available at each level of the solution (ECS service, container image and CloudFormation stack).

Scope: the CI_CD_Pipeline is defined in `.github/workflows/pipeline.yml` (GitHub Actions) and the smoke tests in `scripts/smoke-tests.sh`. The manual procedures in this document are run with AWS CLI and AWS CDK against the account and region of the corresponding Environment.

## Principles

| Decision | Implementation |
| --- | --- |
| One build, two Environments | Images are built once per commit and then promoted; they are not rebuilt for prod |
| Version traceability | Every image is tagged with the commit SHA; the IaC receives that tag through context (`-c image_tag=<sha>`) |
| No long-lived credentials | GitHub OIDC assumes a dedicated IAM role per Environment (ECR push and deployment via the CDK bootstrap roles) |
| Zero-downtime deployment | ECS rolling update with `minimum_healthy_percent=100` and `maximum_percent=200` |
| Rollback by default | ECS deployment circuit breaker with `rollback=true` and automatic CloudFormation rollback |
| Explicit approval for prod | GitHub Environment `prod` with required reviewers |
| Configuration without redeployment | Non-sensitive per-Environment values live in Parameter Store under `/config/{project}/{environment}/`, referenced by ARN and resolved by the ECS agent at task start |

## CI_CD_Pipeline stage flow

Triggers:

| Event | What runs | Purpose |
| --- | --- | --- |
| Push to `main` | Stages 1–9 | The normal flow: validate, build, deploy dev, approve, deploy prod |
| Pull request against `main` | Stages 1–2 only | Runs the three suites and both `docker build` runs before the merge. Nothing is published and no Environment is touched |
| Manual run (`workflow_dispatch`) with no input | Stages 1–9 | Re-runs the full flow for the current ref |
| Manual run with `image_tag` | Stages 1, 4–7, 9 | Deploys an image tag that is already published, skipping the build and publication stages ([application rollback](#2-re-deploying-the-previous-tag-application-rollback)) |

Commits that touch only documentation (`**/*.md`, `docs/**`, `LICENSE`, `.vscode/**`) do not start the pipeline: they cannot change a template or an image, so they do not justify a deployment. Bear this in mind if these jobs are ever configured as required status checks, because a documentation-only pull request would then have no run to report.

![CI_CD_Pipeline stage flow](pipeline-diagram.png)

The diagram source is [`pipeline-diagram.drawio`](pipeline-diagram.drawio). Regenerate the PNG the same way as the
architecture diagram (see [`architecture.md`](architecture.md#architecture-diagram)):

```bash
/Applications/draw.io.app/Contents/MacOS/draw.io --export --format png --scale 2 --border 20 \
  --output docs/pipeline-diagram.png docs/pipeline-diagram.drawio
```

| # | Stage | Contents | Effect of a failure |
| --- | --- | --- | --- |
| 1 | CI | `pytest` in `infra/` (template assertions and property tests with Hypothesis), `pytest` in `app/backend/`, and `npm run lint` / `npm run typecheck` / `npm test` in `app/frontend/` | The pipeline stops before building images; nothing is published to ECR |
| 2 | Build | `docker build` of the Backend_API (port 8080) and the Frontend (port 3000), both multi-stage, tagged with `${{ github.sha }}` | The pipeline stops; because the push never runs, no partial images are left in the Container_Registry |
| 3 | Push to ECR dev | `docker push` to `awsdemo/dev/backend-api` and `awsdemo/dev/frontend` | The pipeline stops reporting the stage; the dev Environment keeps running the previous image |
| 4 | IaC plan | `cdk synth` and `cdk diff` of the dev Environment with the commit tag; the diff is left in the job log as a reviewable plan | A synthesis error (for example, a fail-fast validation from `infra/config/validation.py`) stops the pipeline without touching the Infrastructure |
| 5 | Deploy dev | `cdk deploy` of the dev stacks with `-c image_tag=<sha>` | CloudFormation rolls the failed stack back and the pipeline never reaches the prod approval |
| 6 | Smoke tests dev | `scripts/smoke-tests.sh` against the public entry point of dev | Blocks promotion: the prod job does not run |
| 7 | Manual approval | GitHub Environment `prod` with required reviewers; the approval is recorded in the workflow run | Without approval (or with a rejection) the pipeline ends without applying changes to prod |
| 8 | Push to ECR prod | **The same images** already validated in dev (the artifacts from stage 2) are re-tagged and published to `awsdemo/prod/backend-api` and `awsdemo/prod/frontend`, keeping the SHA tag | The pipeline stops; prod keeps running the previous version |
| 9 | Deploy prod | `cdk diff` and then `cdk deploy` of the prod stacks with the same `image_tag`, using a rolling update and the circuit breaker | The ECS circuit breaker restores the previous version of the service and CloudFormation rolls the stack back |

Each stage is an independent job (or step): on failure, GitHub Actions marks the run as failed, reporting the stage and its detail, and the later stages are left as `skipped`. There is no path that reaches prod without having gone through dev and the smoke tests — including the redeployment path, which skips only the build and publication stages and still depends on a green stage 6 and on the `prod` approval.

### Pipeline authentication

Each deployment job requests a GitHub OIDC token (`permissions: id-token: write`) and assumes the IAM role of the target Environment. No access keys are stored in repository secrets. Each Environment's role only allows publishing to the ECR repositories of that Environment and running CloudFormation through the CDK bootstrap roles of that account and region.

### Smoke tests that gate promotion

`scripts/smoke-tests.sh` validates the following against dev:

- `GET https://{domain}/` returns 200 within ≤ 5 s with server-rendered content.
- `GET https://{domain}/api/status` returns 200 with `"database": "connected"`.
- `curl http://{domain}/` returns 301 to HTTPS.

The three checks always run, so a single execution reports every broken behaviour, and the exit code identifies the first failure: `2` for the SSR home page, `3` for the Backend_API status and `4` for the HTTP to HTTPS redirect (`1` is reserved for a usage error, with no check executed). A failure in any of the three checks leaves the run in a failed state before the approval stage.

Stage 6 resolves the entry point from the Environment configuration (`domain_name` in `infra/config/environments.py`). While an Environment declares no domain it has no ACM certificate either (the compute stack warns about this during synthesis): the pipeline then falls back to the load balancer DNS name published by the compute stack and runs the script with `--no-tls`, which checks the home page and the Backend_API status over HTTP and skips the redirect check, reporting a warning in the run.

## dev → prod promotion procedure

1. **Verify the state of dev.** Locate the workflow run for the commit and confirm that stages 1–6 are green. The commit SHA is the identifier of the version being promoted.
2. **Review the prod plan.** The prod job runs `cdk diff` before the deploy; review the diff in the log to confirm that the Infrastructure changes are the expected ones (especially replacements of stateful resources, such as the RDS instance).
3. **Approve.** In the workflow run, review the pending deployment for the `prod` Environment. The approval is recorded with the user, the timestamp and an optional comment.
4. **Image promotion.** The prod job loads the image artifacts produced in stage 2 (`actions/upload-artifact`, 7-day retention), re-tags them for the prod ECR repositories and pushes them, keeping the SHA tag. Nothing is rebuilt: the artifact deployed to prod is bit for bit the one that passed the dev smoke tests, and the run summary records the digest published per component. Because the promotion depends on those artifacts, the approval must happen within their retention window; after that the pipeline is re-run for the same commit.
5. **Deployment.** `cdk deploy` applies the prod stacks with `-c image_tag=<sha>`. ECS performs the rolling update: it starts the new tasks (up to 200% of `desired_count`) and only drains the previous ones once the new tasks pass the target group health checks, so the service never drops below 100% healthy capacity.
6. **Post-deployment verification.** Run the same smoke test checks against the prod domain and confirm in CloudWatch that the `UnHealthyHostCount`, ALB 5xx error and RDS alarms have not fired. Alarms notify the channel configured per Environment (`alert_email`).

Configuration differences that apply when promoting (they require no code changes, only per-Environment parameterization):

| Parameter | dev | prod |
| --- | --- | --- |
| VPC CIDR | `10.0.0.0/16` | `10.1.0.0/16` |
| NAT gateways | 1 | 2 (1 per AZ) |
| `backend_desired_count` | 1 | 2 |
| RDS instance class | `db.t4g.micro` | `db.t4g.small` |
| Multi-AZ | no | yes |
| Backup retention | 1 day | 7 days |
| Deletion protection | no | yes (enforced by validation) |
| Log retention | 7 days | 30 days |

With `backend_desired_count = 1` in dev, the rolling update uses temporary extra capacity (2 tasks) during the deployment; in prod it starts from 2 tasks and can reach 4.

## Changing a non-sensitive configuration value

The non-sensitive configuration the containers consume lives in Parameter Store under `/config/{project}/{environment}/`, and the task definitions reference each parameter by ARN (the list of parameters and their consumers is in the [README](../README.md#runtime-configuration-in-parameter-store)). The ECS agent resolves those references when the task starts, so changing a value is an **operational action, not a deployment**: no `cdk deploy`, no new image, no pipeline run.

The example below changes the public entry point the Frontend calls; the same three steps apply to any of the Environment's parameters.

**Step 1 — Overwrite the value.** The parameter already exists (the IaC created it), so `--overwrite` is required. Keep `--type String`: this path never holds secrets.

```bash
export ENV_NAME=dev

aws ssm put-parameter \
  --name /config/awsdemo/$ENV_NAME/backend-api-url \
  --value https://dev.example.com \
  --type String \
  --overwrite
```

**Step 2 — Restart the tasks that consume it.** Running tasks keep the value they resolved at start, so the change only reaches the containers on a new task. `--force-new-deployment` starts one with the same task definition, as a rolling update with the circuit breaker: the service does not drop below 100 % healthy capacity.

```bash
aws ecs update-service \
  --cluster awsdemo-$ENV_NAME \
  --service awsdemo-$ENV_NAME-frontend \
  --force-new-deployment
```

Repeat for every service that consumes the parameter (`awsdemo-$ENV_NAME-frontend`, `awsdemo-$ENV_NAME-backend-api`); `cognito-user-pool-id`, `cognito-client-id` and `region` are consumed by both.

**Step 3 — Verify.** Confirm the stored value, that the deployment completed and that the behaviour depending on it is correct:

```bash
# The value Parameter Store now serves
aws ssm get-parameter --name /config/awsdemo/$ENV_NAME/backend-api-url \
  --query 'Parameter.Value' --output text

# Deployment completed and tasks replaced
aws ecs describe-services \
  --cluster awsdemo-$ENV_NAME \
  --services awsdemo-$ENV_NAME-frontend \
  --query 'services[0].deployments[].{status:status,rollout:rolloutState,running:runningCount,desired:desiredCount}'

# Functional check through the public entry point
export PUBLIC_URL=$(aws cloudformation describe-stacks \
  --stack-name awsdemo-$ENV_NAME-compute \
  --query "Stacks[0].Outputs[?OutputKey=='PublicUrl'].OutputValue" --output text)
curl -s -w '\n%{http_code}\n' $PUBLIC_URL/api/status
```

A `rolloutState` of `COMPLETED` with `runningCount` equal to `desiredCount` means every task is running with the new value. Failures during the restart are investigated in the component log group (`/awsdemo/$ENV_NAME/frontend` or `/awsdemo/$ENV_NAME/backend-api`).

Two caveats:

- **The IaC still declares the initial value.** CloudFormation only rewrites a parameter when the value in the template changes, so a later `cdk deploy` leaves the manual value in place as long as its declared source has not changed. To make the change durable, land it at its source (`infra/config/environments.py` for `region`, the corresponding stack for the values derived from constructs) and deploy through the pipeline.
- **Only these values are operator-tunable.** `ENVIRONMENT`, `PORT` and `DB_SECRET_NAME` stay literal in the container definition, and everything that configures CloudFormation resources (health checks, `desired_count`, CPU/memory, CIDRs, retentions) requires an IaC deployment by definition. Secrets are not in this path either: the database credentials stay in Secrets Manager.

### When a referenced parameter is missing or unreadable

The failure happens **before the container runs**. The ECS agent resolves every entry of the `secrets` field at task start; if a referenced parameter does not exist, or the role is not allowed to read it, the agent aborts the task start with a `ResourceInitializationError` naming the parameter ARN and the cause (`ParameterNotFound` or `AccessDeniedException`), never the value. The task never registers with the target group, so it receives no user traffic, and if this happens during a deployment the circuit breaker restores the previous task definition.

The reason is recorded in the service events and in the component's log group:

```bash
# Service events: the abort reason appears here first
aws ecs describe-services \
  --cluster awsdemo-$ENV_NAME \
  --services awsdemo-$ENV_NAME-backend-api \
  --query 'services[0].events[:5].[createdAt,message]' --output table

# The stopped task carries the ResourceInitializationError detail
aws ecs describe-tasks --cluster awsdemo-$ENV_NAME \
  --tasks $(aws ecs list-tasks --cluster awsdemo-$ENV_NAME \
    --service-name awsdemo-$ENV_NAME-backend-api --desired-status STOPPED \
    --query 'taskArns[0]' --output text) \
  --query 'tasks[0].[stopCode,stoppedReason,containers[].reason]'

aws logs tail /awsdemo/$ENV_NAME/backend-api --since 15m
```

Recovery: create or fix the parameter under the Environment's prefix and force a new deployment. As long as the parameter **name** is unchanged, no IaC change is needed. A change of name (or of the set of injected parameters) is an IaC change and goes through the pipeline.

## Rollback procedures

There are three levels, from the most automatic to the most manual. They are worked through in this order.

### 1. ECS circuit breaker (automatic, per service)

Both services are created with `DeploymentCircuitBreaker(rollback=True)`. If the tasks of the new version never become healthy, ECS stops the deployment and automatically restores the previous task definition. Throughout the process the ALB only routes traffic to healthy targets, so failing tasks never receive user traffic.

Parameters that govern detection (defined in the `EcsWebService` construct and in the Environment configuration):

- Target group health check: path `/api/health` for the Backend_API and `/` for the Frontend, 30 s interval, 2 successful checks to declare a task healthy and 3 consecutive failures (`health_check_unhealthy_threshold`) to declare it unhealthy.
- `health_check_grace_period` of 60 s before starting to evaluate a freshly started task.
- `deregistration_delay` of 30 s when draining a target, which bounds the rollback duration.

No intervention is required. To observe it:

```bash
aws ecs describe-services \
  --cluster awsdemo-prod \
  --services awsdemo-prod-backend-api \
  --query 'services[0].deployments[].{status:status,rollout:rolloutState,reason:rolloutStateReason,taskDef:taskDefinition}'
```

A `rolloutState` of `FAILED` with the previous deployment in `PRIMARY` means the automatic rollback has already run and the previous version is in service. The failure reasons are investigated in the component log group: `/awsdemo/prod/backend-api` or `/awsdemo/prod/frontend`.

Note: the circuit breaker reverts the task definition of the service, not the CloudFormation stack. After an automatic rollback, the deployed state of the service no longer matches the `image_tag` of the last `cdk deploy`; the next step (application rollback) reconciles the IaC with the version you want to keep.

### 2. Re-deploying the previous tag (application rollback)

When the new version starts and passes the health checks but has a functional defect, the circuit breaker does not trip. The rollback consists of deploying the image of the previous known-good commit again.

1. Identify the previous tag in the Environment's ECR repository:

   ```bash
   aws ecr describe-images \
     --repository-name awsdemo/prod/backend-api \
     --query 'sort_by(imageDetails,&imagePushedAt)[-5:].{tags:imageTags,pushed:imagePushedAt}' \
     --output table
   ```

   The lifecycle policy keeps the last 10 tagged images per repository, so there is room to go several versions back.

2. Re-deploy that tag. The preferred route is the pipeline, because it keeps the record of the change in a workflow run and still requires the dev smoke tests and the `prod` approval:

   ```bash
   gh workflow run CI_CD_Pipeline -f image_tag=<previous-sha>
   ```

   The run skips stages 2, 3 and 8 (nothing to build, nothing to publish) and goes through stages 1, 4, 5, 6, 7 and 9. Before touching anything it verifies that the tag really exists in the repositories of the Environment, so a tag that never reached prod fails with an explicit message instead of leaving the service unable to pull its image. The tag must have been promoted to prod previously: the Environment's role is scoped to its own repositories and cannot copy an image from the dev registry.

   The equivalent from a workstation, when the pipeline is unavailable:

   ```bash
   cd infra
   cdk deploy awsdemo-prod-compute -c image_tag=<previous-sha>
   ```

   Either way the deployment is a rolling update with the circuit breaker: the previous version comes back with no service downtime.

3. Confirm with the post-deployment checks (public endpoint, `/api/status`, 301 redirect) and verify that the alarms return to the `OK` state.

4. Record the rollback: revert the offending commit on `main` so that the next pipeline run does not promote the defective version again. A rollback performed with the CLI alone is undone by the next push to `main`.

CLI-only alternative, to shorten reaction time during an incident: register the previous task definition revision again (`aws ecs update-service --task-definition awsdemo-prod-backend-api:<revision> --force-new-deployment`). This leaves the CloudFormation stack drifted from the IaC, so it must be reconciled afterwards with step 2.

### 3. CloudFormation rollback (Infrastructure changes)

A `cdk deploy` that fails while creating or updating resources triggers the automatic CloudFormation rollback: the stack returns to its last stable state (`UPDATE_ROLLBACK_COMPLETE`) and keeps the record of the provisioned resources. The Environment stays operational on the previous Infrastructure and the pipeline reports the failed stage without promoting anything.

Situations that require intervention:

- **`UPDATE_ROLLBACK_FAILED`**: a resource could not be rolled back. Fix the cause (for example, an external dependency or a resource modified outside the IaC) and continue:

  ```bash
  aws cloudformation continue-update-rollback --stack-name awsdemo-prod-compute
  ```

- **An Infrastructure change applied successfully but not wanted**: CloudFormation has no "undo". Revert the commit in the IaC and deploy the previous state through the pipeline (or with `cdk deploy` from that commit).
- **Concurrent operation**: if another operation is already in progress on the stack, CloudFormation rejects the second one with an operation-in-progress error. Wait for the first one to finish before retrying.
- **Rollback order across stacks**: the dependencies run `network → database → compute → observability` (with `repository` and `auth` as inputs to `compute`). When reverting several stacks manually, do it in the reverse order of deployment.

### Rollback limits

- **Database**: neither the application rollback nor the stack rollback reverts schema or data changes. For an incompatible schema change, the recovery path is the automated backup (7-day retention in prod) or a manual snapshot taken before the deployment. The prod instance has deletion protection and a snapshot-on-destroy policy.
- **Secrets and configuration**: values are resolved at task start by ARN, from Secrets Manager for the credentials and from Parameter Store for the Environment's non-sensitive configuration; an image rollback alters neither. If the defect is in a non-sensitive value, revert it with [the procedure above](#changing-a-non-sensitive-configuration-value); if it is in a structural value (`ENVIRONMENT`, `PORT`, `DB_SECRET_NAME`) or in the parameters that configure the resources themselves, the change is made in the IaC and deployed.
- **Retained stateful resources**: in prod the ECR repositories and log groups have a retention policy, so they survive a destructive stack rollback and allow investigating the incident and re-deploying an earlier version.

## Decision summary

| Symptom | Procedure |
| --- | --- |
| New tasks fail the health check | None: the ECS circuit breaker already restored the previous version. Investigate in the component log group |
| Tasks never start, with a `ResourceInitializationError` in the service events | Create or fix the parameter under the Environment's prefix and force a new deployment; no IaC deployment is needed if the name is unchanged |
| A non-sensitive configuration value is wrong | `aws ssm put-parameter --overwrite` on the Environment's parameter and `aws ecs update-service --force-new-deployment` ([procedure](#changing-a-non-sensitive-configuration-value)) |
| The new version is healthy but defective | Re-deploy the previous tag (`cdk deploy ... -c image_tag=<previous-sha>`) and revert the commit on `main` |
| `cdk deploy` fails while updating resources | None: CloudFormation rolled the stack back. Fix the IaC and deploy again through the pipeline |
| Stack in `UPDATE_ROLLBACK_FAILED` | `continue-update-rollback` after fixing the cause |
| Infrastructure change applied by mistake | Revert the commit in the IaC and deploy through the pipeline |
| Corrupted data or schema | Restore from an automated backup or snapshot; the application rollback does not apply |
