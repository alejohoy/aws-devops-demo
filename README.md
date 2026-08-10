# aws-devops-demo

Production-ready AWS Infrastructure for a web application, defined entirely as code with **AWS CDK (Python)** and deployed to **two independent Environments** (`dev` and `prod`) from the same code base.

The monorepo contains the IaC, the containerized Sample_Application (Backend_API on FastAPI + Frontend on Next.js with SSR), the CI_CD_Pipeline definition and the Documentation.

| Component | AWS service | Location in the repo |
|---|---|---|
| Networking and isolation | VPC, public/private/isolated subnets, NAT or VPC endpoints | `infra/stacks/network_stack.py` |
| Container_Registry | Amazon ECR (2 repos per Environment) | `infra/stacks/repository_stack.py` |
| Authentication | Amazon Cognito (User Pool + App Client) | `infra/stacks/auth_stack.py` |
| Database | Amazon RDS PostgreSQL + Secrets Manager | `infra/stacks/database_stack.py` |
| Compute and public entry point | Amazon ECS Fargate + Application Load Balancer + ACM + Route 53 | `infra/stacks/compute_stack.py` |
| Observability | CloudWatch Logs, CloudWatch alarms, SNS | `infra/stacks/observability_stack.py` |
| Sample_Application | FastAPI (`:8080`) and Next.js SSR (`:3000`) | `app/backend/`, `app/frontend/` |

Each Environment provisions 6 independent CloudFormation stacks following the `{project}-{environment}-{domain}` naming convention:

```
awsdemo-dev-network        awsdemo-prod-network
awsdemo-dev-repository     awsdemo-prod-repository
awsdemo-dev-auth           awsdemo-prod-auth
awsdemo-dev-database       awsdemo-prod-database
awsdemo-dev-compute        awsdemo-prod-compute
awsdemo-dev-observability  awsdemo-prod-observability
```

Companion Documentation: [architecture decisions](docs/architecture.md), [deployment and rollback strategy](docs/deployment-strategy.md), [cost estimate](docs/costs.md) and [Environment teardown](docs/teardown.md).

---

## 1. Prerequisites

### Tools

| Tool | Minimum version | Used for | Check |
|---|---|---|---|
| Python | 3.12 | Runs the IaC (CDK) and the Backend_API | `python3 --version` |
| Node.js | 20 (22 LTS recommended) | Required by the CDK CLI and to build the Frontend | `node --version` |
| AWS CDK CLI | 2.178 | `bootstrap`, `synth`, `diff`, `deploy`, `destroy` | `cdk --version` |
| AWS CLI | 2.15 | Credentials, verification queries and ECR login | `aws --version` |
| Docker | 24 (with Buildx) | Builds the Backend_API and Frontend images | `docker --version` |
| Git | 2.30 | Tags images with the commit SHA | `git --version` |

Install the CDK CLI with `npm install -g aws-cdk@2`. The versions of `aws-cdk-lib` and the remaining Python dependencies are pinned in `infra/requirements.txt`.

### AWS credentials and permissions

1. An AWS account and a principal (IAM role or user) with active credentials in the environment: `aws sts get-caller-identity` must respond without error.
2. The deployment region must offer ECS Fargate, RDS PostgreSQL and Cognito. `us-east-1` is used by default.
3. Permissions required for a manual deployment:
   - **CDK bootstrap** (once per account and region): CloudFormation, IAM (creation of the bootstrap roles), S3, ECR and SSM. This is the most privileged operation in the flow.
   - **Stack deployment**: CloudFormation plus the services the IaC provisions: EC2/VPC, ELBv2, ECS, ECR, RDS, Secrets Manager, Cognito, ACM, Route 53, CloudWatch, CloudWatch Logs, SNS and IAM (task and execution roles).
   - **Image publishing**: `ecr:GetAuthorizationToken` and push permissions on the `awsdemo/{environment}/*` repositories.

   For the evaluation, the usual approach is a role with `AdministratorAccess` in a test account. In steady-state operation the deployment runs from the pipeline through **GitHub OIDC**, assuming a dedicated IAM role per Environment with least privilege and no long-lived keys (see [docs/deployment-strategy.md](docs/deployment-strategy.md)).
4. **HTTPS (optional but recommended)**: issuing the ACM certificate and publishing the Environment domain requires a **Route 53 hosted zone** in the same account. Without a configured domain the Environment still deploys, but it only exposes HTTP through the load balancer DNS name and synthesis emits an explicit warning.

---

## 2. Initial setup

### Environment variables

None of these variables holds a secret, and account identifiers are not committed (they are read from the environment).

| Variable | Required | Description |
|---|---|---|
| `AWS_ACCOUNT_ID` (or `CDK_DEFAULT_ACCOUNT`) | Yes, to deploy | Target AWS account. If empty, the stacks are synthesized as *environment-agnostic* (useful for `synth` and for the tests, not for `deploy`). |
| `AWS_REGION` (or `CDK_DEFAULT_REGION`) | No | Target region. Defaults to `us-east-1`. |
| `IMAGE_TAG` | No | Tag of the container image to deploy. Equivalent to `-c image_tag=<sha>`. Defaults to `latest`. |

```bash
export AWS_REGION=us-east-1
export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
```

### Python environment for the IaC

```bash
cd infra
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cdk list                      # should list the 12 stacks (6 per Environment)
```

### Per-Environment parameters

Every parameter lives in `infra/config/environments.py` (frozen `EnvironmentConfig` dataclass) and is the **single point of variation** between Environments: stacks and constructs are not duplicated. The validation in `infra/config/validation.py` runs before any stack is instantiated, so an invalid value aborts `cdk synth`/`cdk deploy` naming the offending parameter, without applying any change to the Environment.

| Parameter | dev | prod | Notes |
|---|---|---|---|
| `vpc_cidr` | `10.0.0.0/16` | `10.1.0.0/16` | Must not overlap between Environments |
| `max_azs` | 2 | 2 | Minimum required: 2 |
| `egress_mode` | `nat` | `nat` | `nat` or `endpoints` (no NAT, egress through VPC endpoints) |
| `nat_gateways` | 1 | 2 | High cost: 1 in dev, 1 per AZ in prod |
| `backend_desired_count` | 1 | 2 | Integer ≥ 1 |
| `frontend_desired_count` | 1 | 1 | Integer ≥ 1 |
| `task_cpu` / `task_memory` | 256 / 512 | 256 / 512 | Fargate minimum values |
| `health_check_path` | `/api/health` | `/api/health` | Backend_API health check path |
| `health_check_interval_seconds` | 30 | 30 | |
| `health_check_unhealthy_threshold` | 3 | 3 | Consecutive failures before the task is replaced |
| `db_instance_class` | `db.t4g.micro` | `db.t4g.small` | `db.t4g.micro` is Free Tier eligible |
| `db_multi_az` | `False` | `True` | High cost |
| `db_backup_retention_days` | 1 | 7 | prod ≥ 7, everything else ≥ 1 |
| `db_deletion_protection` | `False` | `True` | **Forced** to `True` in prod during normalization |
| `token_validity_minutes` | 60 | 60 | Validity of the access and ID tokens |
| `log_retention_days` | 7 | 30 | Retention of the application log groups |
| `alarm_evaluation_periods` | 3 | 3 | Consecutive alarm evaluations |
| `alb_5xx_threshold` | 10 | 10 | Threshold for 5xx responses at the entry point |
| `alert_email` | `None` | `None` | **Set this**: destination of the SNS notifications |
| `domain_name` | `None` | `None` | **Set this** to enable HTTPS (e.g. `dev.example.com`) |
| `hosted_zone_id` | `None` | `None` | **Set this**: Route 53 hosted zone of the domain |

Before the first deployment, edit `get_dev_config()` and `get_prod_config()` in `infra/config/environments.py` to set `domain_name`, `hosted_zone_id` and `alert_email` for each Environment. If they are omitted, synthesis warns you: without a domain there is no certificate and no HTTPS, and without an email address the alarms publish to the SNS topic but nobody is notified.

Database credentials are **not a parameter**: RDS generates them and stores them in Secrets Manager, and ECS injects them into the container at runtime by secret ARN.

### Runtime configuration in Parameter Store

The non-sensitive values the containers consume are not fixed inside the synthesized templates. The compute stack publishes each of them as a **plain `String` Parameter Store parameter** under the path convention `/config/{project}/{environment}/{key}` (for example `/config/awsdemo/dev/backend-api-url`) and the task definitions reference them **by ARN**. That prefix is the isolation unit: an Environment's task role can only read parameters under its own `/config/{project}/{environment}/*` path, so dev never reads prod configuration.

The leading `config` segment is required rather than decorative. AWS reserves parameter names beginning with `aws` or `ssm` (case-insensitive) and applies the check to the whole name once the leading slash is dropped, so `/awsdemo/...` is refused by `PutParameter` with `No access to reserved parameter name`. The namespace keeps the path valid while leaving the project name (`awsdemo`) unchanged in stack names, ECR repositories, log groups and alarms.

| Parameter | Consumed by | Injected as | Source of the initial value |
|---|---|---|---|
| `/config/{project}/{environment}/backend-api-url` | Frontend | `BACKEND_API_URL` | Public entry point of the Environment (`domain_name` over HTTPS, or the load balancer DNS name when no domain is configured) |
| `/config/{project}/{environment}/cognito-user-pool-id` | Backend_API, Frontend | `COGNITO_USER_POOL_ID` | User Pool of the Environment's `auth` stack |
| `/config/{project}/{environment}/cognito-client-id` | Backend_API, Frontend | `COGNITO_CLIENT_ID` | App Client of the Environment's `auth` stack |
| `/config/{project}/{environment}/region` | Backend_API, Frontend | `AWS_REGION` | `EnvironmentConfig.region` |

The ECS agent resolves those references **when the task starts** and hands the values to the container as ordinary environment variables. The Sample_Application therefore reads plain environment variables and makes no AWS API call to fetch them, and `cdk synth` reads no parameter value, so synthesis still needs no AWS credentials.

Three values deliberately stay **literal** in the container definition, because they are structural rather than operator-tunable: `ENVIRONMENT` (the Environment's own identity, already part of the parameter path), `PORT` (Frontend, must match the task definition port mapping and the target group) and `DB_SECRET_NAME` (Backend_API, a pointer to the Secrets Manager secret used by the fail-fast startup log). Secrets never travel through Parameter Store: no `SecureString` is created and the database credentials stay in Secrets Manager.

To change one of these values without an IaC deployment, follow [Changing a non-sensitive configuration value](docs/deployment-strategy.md#changing-a-non-sensitive-configuration-value).

### CDK bootstrap

Once per account and region:

```bash
cd infra
cdk bootstrap aws://$AWS_ACCOUNT_ID/$AWS_REGION
```

---

## 3. Deploying the `dev` Environment

Run the steps **in this order**. The Container_Registry must exist before the images are published, and the images before ECS tries to start the tasks.

**Step 1 — Container_Registry.**

```bash
cd infra
source .venv/bin/activate
cdk deploy awsdemo-dev-repository
```

**Step 2 — Build and publish the images.** The tag is the commit SHA, unique per build. Fargate tasks run on `linux/amd64`, so state the platform explicitly (required on Apple Silicon machines).

```bash
export IMAGE_TAG=$(git rev-parse --short HEAD)
export ECR_HOST=$AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com

aws ecr get-login-password --region $AWS_REGION \
  | docker login --username AWS --password-stdin $ECR_HOST

docker build --platform linux/amd64 \
  -t $ECR_HOST/awsdemo/dev/backend-api:$IMAGE_TAG ../app/backend
docker push $ECR_HOST/awsdemo/dev/backend-api:$IMAGE_TAG

docker build --platform linux/amd64 \
  -t $ECR_HOST/awsdemo/dev/frontend:$IMAGE_TAG ../app/frontend
docker push $ECR_HOST/awsdemo/dev/frontend:$IMAGE_TAG
```

**Step 3 — Review the change plan.** `cdk diff` lists the resources to be created, modified and deleted before anything is applied.

```bash
cdk diff "awsdemo-dev-*" -c image_tag=$IMAGE_TAG
```

**Step 4 — Deploy the remaining stacks.** CDK resolves the order from the dependencies: `network` → `database` → `compute` → `observability`, with `repository` and `auth` as inputs to `compute`.

```bash
cdk deploy "awsdemo-dev-*" -c image_tag=$IMAGE_TAG --require-approval broadening
```

The first deployment takes roughly 20–30 minutes: RDS and ACM certificate validation are the slowest stages. If the Environment declares `domain_name` without `hosted_zone_id`, the deployment stalls waiting for the DNS validation records to be created manually.

**Step 5 — Verify.** See section [5. Post-deployment verification](#5-post-deployment-verification).

**Step 6 — Confirm the alarm subscription.** SNS sends a confirmation email to `alert_email`; no notifications arrive until you accept it.

To deploy later changes, just repeat steps 2 to 4 with the new `IMAGE_TAG`. ECS performs a rolling update (`minimum_healthy_percent=100`, `maximum_percent=200`) with a circuit breaker: if the new version does not pass its health checks, it never receives traffic and ECS restores the previous version.

---

## 4. Deploying the `prod` Environment

The flow is identical, changing the stack selector and the target ECR repository. The same image validated in dev is promoted to prod: it is not rebuilt, it is re-tagged with the same `IMAGE_TAG` in the prod registry.

```bash
cd infra
source .venv/bin/activate

# 1. prod Container_Registry
cdk deploy awsdemo-prod-repository

# 2. Promote the images already validated in dev
docker pull  $ECR_HOST/awsdemo/dev/backend-api:$IMAGE_TAG
docker tag   $ECR_HOST/awsdemo/dev/backend-api:$IMAGE_TAG \
             $ECR_HOST/awsdemo/prod/backend-api:$IMAGE_TAG
docker push  $ECR_HOST/awsdemo/prod/backend-api:$IMAGE_TAG

docker pull  $ECR_HOST/awsdemo/dev/frontend:$IMAGE_TAG
docker tag   $ECR_HOST/awsdemo/dev/frontend:$IMAGE_TAG \
             $ECR_HOST/awsdemo/prod/frontend:$IMAGE_TAG
docker push  $ECR_HOST/awsdemo/prod/frontend:$IMAGE_TAG

# 3. Reviewable change plan (requires explicit approval before applying)
cdk diff "awsdemo-prod-*" -c image_tag=$IMAGE_TAG

# 4. Deployment
cdk deploy "awsdemo-prod-*" -c image_tag=$IMAGE_TAG --require-approval broadening
```

Operational differences between prod and dev:

- The database is deployed **Multi-AZ**, with 7-day backup retention and **deletion protection enforced by the IaC**: destroying the instance requires disabling that protection explicitly, and a final snapshot is taken.
- The ECR repositories are kept (`RETAIN`) when the stack is destroyed, so the images remain available for auditing or rollback.
- The Backend_API starts with 2 tasks and the VPC uses one NAT gateway per availability zone.
- In the automated flow, promotion to prod requires an **explicit approval** recorded in the `prod` GitHub Environment, and it is only offered if the dev smoke tests passed ([docs/deployment-strategy.md](docs/deployment-strategy.md)).

---

## 5. Post-deployment verification

Get the public entry point of the Environment from the compute stack outputs (replace `dev` with `prod` as appropriate):

```bash
export ENV_NAME=dev
export PUBLIC_URL=$(aws cloudformation describe-stacks \
  --stack-name awsdemo-$ENV_NAME-compute \
  --query "Stacks[0].Outputs[?OutputKey=='PublicUrl'].OutputValue" --output text)
echo $PUBLIC_URL
```

### Endpoints

| # | Check | Command | Expected result |
|---|---|---|---|
| 1 | Frontend SSR | `curl -s -o /dev/null -w '%{http_code} %{time_total}s\n' $PUBLIC_URL/` | `200` within 5 s |
| 2 | Server-rendered connectivity status | `curl -s $PUBLIC_URL/ \| grep -oE 'conectado\|sin conexión'` | `conectado` |
| 3 | Dynamic (not static) rendering | `curl -s $PUBLIC_URL/ \| grep -oE '[0-9T:.-]+Z'` twice in a row | A different timestamp in each response: the page is generated on every request |
| 4 | Backend_API health | `curl -s $PUBLIC_URL/api/health` | `200` with `{"status":"ok"}` |
| 5 | Database connectivity | `curl -s -w '\n%{http_code}\n' $PUBLIC_URL/api/status` | `200` with `{"database":"connected"}`. A `503` with `{"database":"error", ...}` signals a connection failure, distinguishable from a successful response |
| 6 | Protected endpoint without a token | `curl -s -o /dev/null -w '%{http_code}\n' $PUBLIC_URL/api/protected` | `401`: the operation does not run |
| 7 | HTTP → HTTPS redirect | `curl -s -o /dev/null -D - http://<domain>/` | `301` with `Location: https://<domain>/` (only if the Environment has a `domain_name`) |
| 8 | TLS 1.2 or higher | `openssl s_client -connect <domain>:443 -tls1_2 </dev/null` | Successful handshake with the domain certificate; TLS 1.0/1.1 rejected |

For step 6 with a valid token: register a user in the Environment's User Pool (password policy: at least 8 characters with an uppercase letter, a lowercase letter, a digit and a special character), sign in and send the access token in `Authorization: Bearer <token>`; the response must be `200`. A token issued by another Environment's User Pool returns `401`.

```bash
aws cloudformation describe-stacks --stack-name awsdemo-$ENV_NAME-auth \
  --query "Stacks[0].Outputs" --output table   # UserPoolId and UserPoolClientId
```

### Infrastructure

| Check | Command | Expected result |
|---|---|---|
| ECS services stable | `aws ecs describe-services --cluster awsdemo-$ENV_NAME --services awsdemo-$ENV_NAME-frontend awsdemo-$ENV_NAME-backend-api --query "services[].[serviceName,runningCount,desiredCount]" --output table` | `runningCount` equal to `desiredCount` in both services |
| Load balancer targets healthy | `aws elbv2 describe-target-health --target-group-arn $(aws elbv2 describe-target-groups --names awsdemo-$ENV_NAME-backend-api --query "TargetGroups[0].TargetGroupArn" --output text)` | All targets `healthy` |
| Logs per component and Environment | `aws logs tail /awsdemo/$ENV_NAME/backend-api --since 10m` | Backend_API startup lines. The Frontend uses `/awsdemo/$ENV_NAME/frontend` |
| No alarms triggered | `aws cloudwatch describe-alarms --alarm-name-prefix awsdemo-$ENV_NAME --query "MetricAlarms[].[AlarmName,StateValue]" --output table` | All in `OK` (or `INSUFFICIENT_DATA` during the first few minutes) |
| Database private and encrypted | `aws rds describe-db-instances --db-instance-identifier awsdemo-$ENV_NAME-postgres --query "DBInstances[].[PubliclyAccessible,StorageEncrypted,MultiAZ,BackupRetentionPeriod]" --output table` | `False`, `True`, and Multi-AZ/retention according to the Environment |
| Tagging | `aws resourcegroupstaggingapi get-resources --tag-filters Key=Environment,Values=$ENV_NAME --query "length(ResourceTagMappingList)"` | Resources tagged with `Project`, `Environment` and `ManagedBy` |

If step 5 returns `503`, check in this order: the database security group (it only accepts port 5432 from the Backend_API group), the state of the RDS instance and the logs in `/awsdemo/$ENV_NAME/backend-api`. A startup that fails because the secret is unreachable logs the **name** of the secret, never its value, and exits the task with a non-zero code.

---

## 6. Running the tests locally

```bash
# IaC: assertion tests over the templates and property tests (Hypothesis)
cd infra && source .venv/bin/activate && pytest

# Backend_API
cd app/backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest

# Frontend
cd app/frontend
npm ci
npm run lint && npm run typecheck && npm test
```

Synthesis and the tests need no AWS credentials: the stacks are synthesized without access to the account.

```bash
cd infra && cdk synth awsdemo-dev-network   # CloudFormation template in cdk.out/
```

---

## 7. Destroying the Environment

When you are done with the evaluation, follow [docs/teardown.md](docs/teardown.md): it covers the resources that block deletion (ECR images, deletion protection and RDS snapshots), the ones that survive `cdk destroy` (logs, backups, bootstrap resources) and how to verify that no resource is still incurring cost.
