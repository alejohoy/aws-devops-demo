# Architecture

This document describes the architecture provisioned by the IaC in this repository and the decisions behind it, including the alternatives considered and their cost and scalability trade-offs (Reqs 11.1, 11.3).

Everything described here is implemented in `infra/`: the 6 stacks under `infra/stacks/`, the reusable construct `infra/app_constructs/ecs_web_service.py` and the assembly in `infra/app.py`. The only point of variation between Environments is `infra/config/environments.py`.

## Architecture diagram

![Architecture of a single Environment](architecture-diagram.png)

The diagram source is [`architecture-diagram.drawio`](architecture-diagram.drawio), which uses the official AWS
architecture icon set. Edit it in [draw.io desktop](https://github.com/jgraph/drawio-desktop/releases), in the
free web app at [app.diagrams.net](https://app.diagrams.net) (File > Open from > Device) or with the VS Code
draw.io extension. To regenerate the PNG after editing it:

```bash
/Applications/draw.io.app/Contents/MacOS/draw.io --export --format png --scale 2 --border 20 \
  --output docs/architecture-diagram.png docs/architecture-diagram.drawio
```

On Linux the CLI is `drawio` instead of the macOS application path. Without draw.io desktop, export manually
from the web app with File > Export as > PNG at 2x scale.

## Components per stack

Every Environment instantiates the same 6 CloudFormation stacks, named `{project}-{environment}-{domain}` (for example `awsdemo-dev-network`), which keeps Environments isolated: an operation on dev never touches prod resources.

| Stack | Main resources | Consumes |
|---|---|---|
| `network` | VPC, 3 subnet tiers across 2 AZs, NAT gateways or VPC endpoints, 4 security groups | — |
| `repository` | 2 ECR repositories (`backend-api`, `frontend`) with scan on push and a lifecycle policy | — |
| `auth` | Cognito User Pool + public App Client (SRP) | — |
| `database` | RDS PostgreSQL 16 instance in isolated subnets, secret in Secrets Manager | `network` |
| `compute` | ECS cluster, ALB, ACM certificate, Route 53 records, 2 Fargate services and the Environment's Parameter Store parameters under `/{project}/{environment}/` | `network`, `repository`, `auth`, `database` |
| `observability` | SNS topic with an email subscription and 4 CloudWatch alarms | `compute`, `database` |

Dependencies are resolved by passing construct objects between stacks; CloudFormation materializes them as exports/imports and derives the deployment order from them.

The Environment's non-sensitive configuration parameters are created by the `compute` stack and consumed in that same stack: the parameters and the task definitions that reference them live together, so there is no cross-stack export and the reference by ARN is always resolved inside one template.

## Network topology

Three subnet tiers across 2 availability zones, based on how exposed each component needs to be:

| Tier | Type | Contents |
|---|---|---|
| `public` (/24) | public | ALB and, in `nat` mode, the NAT gateways. The only tier with direct internet exposure |
| `app` (/20) | private with egress (or isolated in `endpoints` mode) | Fargate tasks for the Frontend and the Backend_API, with no public IP |
| `data` (/24) | private isolated | RDS instance, with no inbound or outbound internet route |

Security groups deny all ingress by default, and rules between internal components reference security groups rather than IP ranges:

| Group | Port | Source |
|---|---|---|
| `sg-alb` | 80, 443 | `0.0.0.0/0` (the only one with ingress from the internet) |
| `sg-frontend` | 3000 | `sg-alb` |
| `sg-backend` | 8080 | `sg-alb` |
| `sg-database` | 5432 | `sg-backend` |

CIDRs do not overlap across Environments (dev `10.0.0.0/16`, prod `10.1.0.0/16`), and `infra/config/validation.py` verifies this before synthesizing any stack.

## Traffic flows

1. The user resolves the Environment domain in Route 53, which points at the ALB through A/AAAA alias records.
2. The HTTP :80 listener responds with a 301 redirect to the HTTPS equivalent.
3. The HTTPS :443 listener presents the domain's ACM certificate with a TLS 1.2 or higher security policy, and routes by path: `/api/*` to the Backend_API target group (:8080) and everything else to the Frontend one (:3000).
4. On every request the Frontend calls `GET /api/status` on the Backend_API through the public entry point it receives in `BACKEND_API_URL` (delivered from Parameter Store, see flow 7), and renders the result server side.
5. The Backend_API opens a PostgreSQL connection to port 5432 on the RDS instance, whose security group only accepts traffic from `sg-backend`, and runs a real query to confirm connectivity.
6. For `GET /api/protected`, the Backend_API validates the JWT signature against the JWKS of its own Environment's User Pool. A token from another Environment, an expired token or a malformed one is rejected with 401.
7. All externalized configuration reaches the containers through a single mechanism: the `secrets` field of the container definition, which carries **references by ARN and never values**. Database credentials point at the Secrets Manager secret, and the Environment's non-sensitive values (`BACKEND_API_URL`, `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID`, `AWS_REGION`) point at the Parameter Store parameters the `compute` stack creates under `/{project}/{environment}/`. Neither kind of value appears in the template or in the repository.
8. The ECS agent resolves those references when the task starts and presents them to the container as ordinary environment variables. From the container's point of view both sources look identical, so the Sample_Application makes no AWS SDK call to read its configuration; synthesis reads no parameter value either, which keeps `cdk synth` free of AWS credentials. Only `ENVIRONMENT`, `PORT` (Frontend) and `DB_SECRET_NAME` (Backend_API) stay literal in the template, because they are structural rather than operator-tunable. Changing a parameter value and restarting the tasks applies it with no IaC deployment ([procedure](deployment-strategy.md#changing-a-non-sensitive-configuration-value)).
9. GitHub Actions assumes a dedicated per-Environment IAM role through OIDC, pushes images tagged with the commit SHA to that Environment's ECR repositories and runs `cdk deploy`.
10. Services send stdout/stderr through the `awslogs` driver to one log group per component (`/{project}/{environment}/{component}`), which makes it possible to filter by component and by Environment. CloudWatch alarms notify the Environment's SNS topic.

## Architecture decisions

### Compute: ECS on Fargate

**Choice**: Amazon ECS with Fargate capacity; one task definition and one service per component, both generated by the same `EcsWebService` construct. dev uses the smallest Fargate size (0.25 vCPU / 512 MiB) with 1 task per service; prod scales the Backend_API to 2 tasks.

ECS is a constraint of the assignment; the actual decision is the capacity mode.

| Alternative | Cost | Scalability | Why not |
|---|---|---|---|
| **Fargate** (chosen) | ~USD 9 per 0.25 vCPU/512 MiB task running continuously; no free tier | Scales per task, in seconds, with no idle capacity to manage | — |
| ECS on EC2 (`t4g.micro`/`t2.micro`) | Eligible for the EC2 Free Tier for 12 months; after that, similar or higher cost because of reserved capacity | Requires scaling two planes: tasks and cluster capacity (ASG, capacity providers) | The savings depend on a temporary Free Tier and in exchange add OS patching, AMI management and instance draining: operational load that adds nothing to what the evaluation demonstrates |
| App Runner | Per vCPU/GB pricing with scale-to-zero compute | Very simple, but opinionated | It does not allow the network and security group control that Req 1 demands, nor a shared ALB with path-based routing |
| Lambda + API Gateway | Near-zero cost at rest, with a permanent Free Tier | Excellent for APIs with irregular traffic | The Next.js SSR Frontend with a persistent process and the sustained PostgreSQL connection fit poorly with the invocation model and cold starts |

**Accepted trade-off**: Fargate has no free tier, so continuously running tasks are the Environment's second fixed cost after NAT and ALB. This is offset with minimum sizes and `desired_count=1` in dev; the justification with estimated cost is in [`costs.md`](costs.md).

**Scalability consequences**: the native rolling update (`minimum_healthy_percent=100`, `maximum_percent=200`) keeps the service serving traffic throughout the deployment, and the deployment circuit breaker with rollback returns the service to the previous version if the new one fails its health checks. Scaling up means changing `backend_desired_count`, `task_cpu` and `task_memory` in the Environment configuration; the natural next step is adding CPU target tracking scaling, which the construct already prepares for by exposing `service`.

### Database: RDS PostgreSQL

**Choice**: Amazon RDS for PostgreSQL 16, a single `db.t4g.micro` instance in dev and `db.t4g.small` Multi-AZ in prod, 20 GiB gp3, encryption at rest always enabled, daily automated backups (1 day of retention in dev, 7 in prod) and credentials generated by Secrets Manager.

| Alternative | Cost | Scalability | Why not |
|---|---|---|---|
| **RDS PostgreSQL `db.t4g.micro`** (chosen) | Eligible for the RDS Free Tier (750 h/month of a t4g.micro instance and 20 GiB for 12 months) | Scales vertically by changing the instance class; read replicas if read scaling is needed | — |
| Aurora Serverless v2 | Billed per ACU-hour with no Free Tier: with the usual 0.5 ACU minimum capacity, on the order of USD 40/month for compute alone | Automatically scales compute with load; distributed and more durable storage | The base cost is several times that of the chosen instance, for a demo workload that does not need database elasticity |
| Provisioned Aurora PostgreSQL | No Free Tier; a more expensive instance than the RDS equivalent | Better performance and faster failover | Same cost argument, with no observable benefit for this workload |
| DynamoDB | Permanent Free Tier and very cheap on demand | Scales practically without limit | It is not relational: it fails Req 4.1 and the `SELECT 1` the application uses to prove connectivity |
| Self-managed PostgreSQL on EC2 | Only the instance cost | Same as RDS but manual | Backups, patching, encryption and Multi-AZ would become our own work; that is exactly what a managed service removes |

**Accepted trade-off**: a single instance in dev means an AZ failover leaves the Environment without a database. That is acceptable in a development Environment, and `db_multi_az` is parameterized: prod enables it (roughly double the database compute cost) without changing a line of IaC.

**Operational consequences**: prod adds deletion protection, forced by configuration normalization, and `removal_policy=SNAPSHOT`, so destroying the Environment produces a final snapshot before deleting the instance. In dev the policy is `DESTROY` so no residual cost is left behind.

### Authentication: Cognito User Pools

**Choice**: one Cognito User Pool and one public App Client (SRP flow, no client secret) per Environment, with a password policy declared in the IaC (minimum 8 characters, uppercase, lowercase, number and symbol) and parameterized token validity (60 minutes for access and id, 30 days for refresh). The Backend_API validates JWTs against the JWKS of its own Environment's pool.

| Alternative | Cost | Scalability | Why not |
|---|---|---|---|
| **Cognito User Pools** (chosen) | Free tier on the order of 10,000 monthly active users per pool, with no 12-month limit; USD 0 in this evaluation | Managed regional service, with no capacity to size | — |
| Auth0, Okta or another external IdP | Limited free tier and a jump to paid plans based on active users | Highly scalable and with more IdP functionality | Adds a provider outside the AWS account, with its own credential management, and brings nothing the evaluation needs |
| Custom identity (user table + app-signed JWTs) | Apparently free | Scales like the application | Makes password hashing, account recovery, signing key rotation and secure storage our own problem: a risk surface out of proportion to the value delivered |
| Cognito with Identity Pools (temporary AWS credentials) | Same as the chosen option | Same | The application does not need the browser to call AWS services directly: User Pools with JWT validation in the backend are enough |

**Accepted trade-off**: Cognito gives less freedom to customize the sign-up and sign-in experience than a dedicated IdP, and its API has quirks (for example, the sign-in alias cannot be changed after the pool is created). In exchange: zero cost, zero infrastructure and immediate per-Environment isolation: each Environment has its own pool, so a dev token is invalid in prod.

### Internet egress from the private subnets

**Choice**: a mechanism selectable per Environment through the `egress_mode` parameter, with `nat` as the default (1 NAT gateway in dev, 2 in prod) and `endpoints` as a NAT-free alternative (interface VPC endpoints for ECR api/dkr, CloudWatch Logs and Secrets Manager, plus the S3 gateway endpoint from which ECR serves image layers).

| Alternative | Cost | Scalability | Why not |
|---|---|---|---|
| **NAT gateway** (default) | ~USD 32/month per gateway plus ~USD 0.045/GB processed; no Free Tier | Managed, redundant within its AZ, up to 45 Gbps | — |
| **VPC endpoints** (`egress_mode=endpoints`) | ~USD 7.2/month per interface endpoint and AZ (4 endpoints × 2 AZs ≈ USD 58/month); the S3 gateway endpoint is free | Scales like the underlying service; traffic never leaves the AWS network | With 4 endpoints across 2 AZs it ends up more expensive than a single NAT gateway; it only wins if the internet route must be removed entirely |
| NAT instance on EC2 | Eligible for the EC2 Free Tier for 12 months | Limited by the instance bandwidth; no automatic high availability | It is the cheapest component and the most fragile: a single point of failure that has to be patched and monitored |
| No internet egress | USD 0 | — | Tasks could not pull their image from ECR or write logs; only viable with the endpoints variant |

**Accepted trade-off**: the NAT gateway is the Environment's largest fixed cost and is not Free Tier eligible. It is mitigated with a single gateway in dev (which gives up AZ independence for egress traffic: if the gateway's AZ goes down, tasks in the other AZ lose egress) and the choice is left open through configuration, both in count and in mechanism.

**When to switch to `endpoints`**: if the requirement is that the private subnets have no internet route at all, or if per-GB egress traffic grows enough to exceed the cost of the endpoints. The change is a configuration value: the network stack provisions the application tier as isolated subnets and creates the endpoints with HTTPS ingress restricted to the Frontend and Backend_API security groups.

### Public entry point: a single shared ALB

**Choice**: one Application Load Balancer per Environment, with an HTTPS :443 listener (ACM certificate validated by DNS through Route 53, TLS 1.2+ policy) and path-based routing to two target groups.

| Alternative | Cost | Scalability | Why not |
|---|---|---|---|
| **A single shared ALB** (chosen) | ~USD 16/month plus LCUs; no Free Tier | Scales automatically; adding a component means adding a rule and a target group | — |
| One ALB per service | Doubles the fixed cost | Same | Two load balancers for two components of the same domain adds no useful isolation |
| API Gateway + internal ALB | Per request, with a Free Tier | Highly scalable | Fits poorly with SSR (HTML responses, streaming, headers) and adds a hop that contributes nothing here |
| CloudFront in front of the ALB | Adds transfer and requests, with a generous free tier | Improves global latency and absorbs spikes | Real benefit in production with a distributed audience; for the evaluation it would add another layer of invalidation and debugging |

**Accepted trade-off**: the Frontend calls the Backend_API through the public entry point, not over an internal address. That makes the SSR call leave to the ALB and come back in, which adds latency and traffic compared with a direct service-to-service call (for example with ECS Service Connect). In exchange it keeps a single URL per Environment, lets the Frontend and the browser share the same configuration, and makes it possible to verify the same path a user travels. At real volume, the next step is Service Connect or Cloud Map for the internal call.

If an Environment does not declare `domain_name`, no valid certificate can be issued: the stack synthesizes only the HTTP listener to the Frontend and emits a warning during synthesis identifying the missing parameter. The Environment remains deployable for testing, but the absence of TLS is explicit, not silent.

### CI/CD: GitHub Actions with OIDC

**Choice**: a GitHub Actions workflow that runs lint and tests for all three code bases, builds the images tagged with the commit SHA, deploys dev and promotes to prod after an approval recorded in a GitHub Environment. AWS authentication is through OIDC against a dedicated per-Environment IAM role, with no long-lived keys.

| Alternative | Cost | Scalability | Why not |
|---|---|---|---|
| **GitHub Actions + OIDC** (chosen) | Minutes included for public repositories; no AWS resources to maintain | Enough for the volume of a monorepo | — |
| CodePipeline + CodeBuild | Cost per active pipeline and per build minute | Native AWS integration | Adds AWS resources to provision and maintain to solve something the repository already solves where the code lives |
| IAM access keys in repository secrets | USD 0 | — | Long-lived credentials in a secret: exactly what OIDC removes |

Details about stages, promotion and rollback are in [`deployment-strategy.md`](deployment-strategy.md).

## Variation between Environments

All differences between dev and prod are values in `infra/config/environments.py`; there is no per-Environment conditional code in the stacks beyond the production invariants that normalization enforces.

| Parameter | dev | prod |
|---|---|---|
| VPC CIDR | `10.0.0.0/16` | `10.1.0.0/16` |
| NAT gateways | 1 | 2 (one per AZ) |
| Backend_API tasks | 1 | 2 |
| CPU / memory per task | 256 / 512 | 256 / 512 (parameterizable) |
| DB instance class | `db.t4g.micro` | `db.t4g.small` |
| DB Multi-AZ | disabled | enabled |
| Backup retention | 1 day | 7 days |
| DB deletion protection | disabled | forced to enabled |
| Log retention | 7 days | 30 days |
| DB removal policy | `DESTROY` | `SNAPSHOT` |

Validation in `infra/config/validation.py` runs before the first stack is instantiated: integer counts ≥ 1, well-formed and non-overlapping CIDRs, retention ≥ 7 days in prod and ≥ 1 elsewhere, `egress_mode` consistent with `nat_gateways`, and positive health check parameters. An invalid value aborts `cdk synth` and `cdk deploy` with a message identifying the Environment, the parameter and the value, without applying any change.

## Cross-cutting security

- **Least privilege**: each component has its own task role and execution role per Environment, created with no permissions and no broad managed policies. The permissions that are added target specific resources: the Environment's ECR repository, the component's log group, the injected secret and the Environment's own `/{project}/{environment}/*` Parameter Store prefix, which no other Environment's pattern matches.
- **Secrets**: database credentials are generated by Secrets Manager and injected by ARN. The template only contains the reference; outputs publish the secret ARN and the instance endpoint, never a username or password. The Backend_API also receives `DB_SECRET_NAME` so it can identify the secret in its startup logs without exposing its value. Parameter Store carries non-sensitive configuration only: every parameter is a plain `String`, never a `SecureString`.
- **Fail-fast startup**: if the secret is not accessible or is incomplete, the Backend_API logs the secret name and exits with a non-zero code instead of starting in a degraded state.
- **Encryption**: at rest in RDS (always) and in the ECR repositories (service-managed AES-256); in transit with TLS 1.2 or higher at the public entry point, with a 301 redirect from HTTP.
- **Tagging**: `ManagedBy` is applied at the application level and `Project` with `Environment` to each Environment's stacks, so every taggable resource is attributed to its project and Environment.
- **Repository**: `.gitignore` excludes secrets, credentials, `cdk.out/` and `.env` files; the AWS account is read from environment variables and is not versioned.

## Observability

- **Logs**: one log group per component and Environment (`/{project}/{environment}/{component}`) fed by the `awslogs` driver, with parameterized retention. In prod they are preserved after the stack is destroyed; in dev they are deleted.
- **Metrics**: CPU and memory of the ECS services (available without Container Insights, which is billed separately), RDS CPU, connections and free storage, and ALB response codes and healthy host count. Alarms aggregate over a 1-minute period, below the required 5-minute maximum.
- **Alarms** (all publish to the Environment's SNS topic, with a parameterized email subscription):
  - `UnHealthyHostCount >= 1` on the Backend_API target group across the configured consecutive evaluations (3 by default), treating missing data as breaching so a total outage is not hidden.
  - 5xx responses at the entry point (load balancer and application ones combined) above the Environment threshold.
  - Database CPU above 80 % and free storage below 20 % of what is provisioned.
- If an Environment does not declare `alert_email`, the topic is still created and synthesis warns that nobody receives the notification.

## Related documents

- [`../README.md`](../README.md): prerequisites, configuration and deployment steps.
- [`deployment-strategy.md`](deployment-strategy.md): pipeline stages, dev → prod promotion and rollback.
- [`costs.md`](costs.md): monthly estimate per Environment and component.
- [`teardown.md`](teardown.md): full destruction of an Environment and residual cost verification.
