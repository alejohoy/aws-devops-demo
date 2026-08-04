# Cost estimate

This document estimates the monthly cost in USD of each Environment of the solution, broken down by Infrastructure component (network, compute, database, authentication and observability), and records the justification for the components that have no AWS Free Tier eligible option (Reqs 12.4, 12.5).

## Pricing method and source

| Aspect | Value |
| --- | --- |
| Price source | AWS Price List API (`aws pricing get-products`), On-Demand terms |
| Query date | July 27, 2026 |
| Region | `us-east-1` (default value in `infra/config/environments.py`) |
| Hours per month | 730 (24 × 365 ÷ 12) |
| Taxes | Not included |
| Discounts | No Savings Plans or Reserved Instances; the design is 100% On-Demand |

On-Demand prices change over time. To reproduce the figures in this document with current prices, query the same API, for example:

```bash
aws pricing get-products --region us-east-1 --service-code AmazonECS \
  --filters Type=TERM_MATCH,Field=regionCode,Value=us-east-1 \
  --query 'PriceList' --output text | grep -i fargate
```

The estimates in this document cover the Infrastructure deployed by the IaC. They exclude domain registration in Route 53 (an annual registrar charge, not a monthly one), GitHub Actions minutes and the cost of the AWS account itself (support, etc.).

## Billable resource inventory per Environment

The values come from the per-Environment configuration (`infra/config/environments.py`), the single point of variation between Environments (Req 6.2).

| Resource | Source | `dev` (demo) | `prod` (production) |
| --- | --- | --- | --- |
| NAT gateways | `nat_gateways`, `egress_mode="nat"` | 1 | 2 (one per AZ) |
| VPC, subnets, route tables, security groups | `NetworkStack` | No cost | No cost |
| Public IPv4 addresses | 2 for the ALB (one per AZ) + 1 per NAT gateway | 3 | 4 |
| Application Load Balancer | `ComputeStack` | 1 | 1 |
| Fargate tasks | `backend_desired_count` + `frontend_desired_count` | 1 + 1 = 2 | 2 + 1 = 3 |
| Task size | `task_cpu` / `task_memory` | 0.25 vCPU / 0.5 GB | 0.25 vCPU / 0.5 GB |
| ECS cluster | `ComputeStack`, Container Insights disabled | No cost | No cost |
| ECR repositories | `RepositoryStack` (2 per Environment, lifecycle capped at 10 images) | 2 | 2 |
| RDS PostgreSQL instance | `db_instance_class` / `db_multi_az` | `db.t4g.micro`, Single-AZ | `db.t4g.small`, Multi-AZ |
| gp3 storage | `ALLOCATED_STORAGE_GIB` | 20 GiB | 20 GiB (billed as Multi-AZ) |
| Backup retention | `db_backup_retention_days` | 1 day | 7 days |
| Credentials secret | Secrets Manager (`from_generated_secret`) | 1 | 1 |
| Cognito user pool | `AuthStack` | 1 | 1 |
| Public ACM certificate | `ComputeStack` | 1 (no cost) | 1 (no cost) |
| Route 53 hosted zone | Pre-existing, referenced by `hosted_zone_id` | 1 | 1 |
| Application log groups | `EcsWebService`, `log_retention_days` | 2, 7-day retention | 2, 30-day retention |
| CloudWatch alarms | `ObservabilityStack` | 4 alarms (5 alarm metrics) | 4 alarms (5 alarm metrics) |
| SNS topic + email subscription | `ObservabilityStack` | 1 | 1 |

The ALB 5xx alarm uses a math expression over two metrics (`elb5xx + target5xx`), and CloudWatch bills alarms per evaluated metric: 4 alarms amount to 5 alarm metrics.

## Usage assumptions

The demo runs low traffic; production is sized for moderate traffic. These assumptions drive the estimate the most, so they are stated explicitly:

| Assumption | `dev` | `prod` |
| --- | --- | --- |
| Data processed by NAT gateway (image pulls, AWS API calls) | 10 GB/month | 50 GB/month |
| ALB capacity consumed | 1 LCU-hour average | 2 LCU-hour average |
| Outbound data transfer to the internet | 5 GB/month | 100 GB/month |
| ECR storage (10 images per repository) | 5 GB | 10 GB |
| Application logs ingested | 2 GB/month | 10 GB/month |
| RDS backup storage | 20 GB (≤ provisioned storage) | 25 GB |
| Monthly active users (MAU) in Cognito | < 50 | < 500 |
| Email notifications from SNS | < 100/month | < 100/month |
| Environments running | 24 × 7 | 24 × 7 |

Outbound transfer to the internet stays within the global free allowance of 100 GB/month in both Environments, so it shows up as 0.00 USD. If `prod` exceeds that allowance, the overage is billed at 0.09 USD/GB (first 10 TB).

## Unit prices queried

| Component | Dimension | Price (USD) |
| --- | --- | --- |
| Fargate (Linux/x86) | vCPU-hour | 0.04048 |
| Fargate (Linux/x86) | memory GB-hour | 0.004445 |
| Fargate (Linux/ARM) | vCPU-hour / GB-hour | 0.03238 / 0.00356 |
| Application Load Balancer | load balancer hour | 0.0225 |
| Application Load Balancer | LCU-hour | 0.008 |
| NAT gateway | hour | 0.045 |
| NAT gateway | GB processed | 0.045 |
| Public IPv4 address in use | hour | 0.005 |
| Interface VPC endpoint | hour per endpoint and AZ | 0.010 |
| RDS PostgreSQL `db.t4g.micro` | hour Single-AZ / Multi-AZ | 0.016 / 0.032 |
| RDS PostgreSQL `db.t4g.small` | hour Single-AZ / Multi-AZ | 0.032 / 0.065 |
| RDS gp3 storage | GB-month Single-AZ / Multi-AZ | 0.115 / 0.230 |
| RDS backups above the free allowance | GB-month | 0.095 |
| Secrets Manager | secret-month | 0.40 |
| Secrets Manager | 10,000 API calls | 0.05 |
| CloudWatch Logs | GB ingested (Standard class) | 0.50 |
| CloudWatch Logs | GB-month stored | 0.03 |
| CloudWatch | standard resolution alarm (per metric-month) | 0.10 |
| SNS | email notification (after the first 1,000 free) | 0.00002 |
| ECR | GB-month stored | 0.10 |
| Route 53 | hosted zone-month (first 25) | 0.50 |
| Cognito user pools (Essentials plan) | MAU after the first 10,000 free | 0.015 |
| ACM, public certificate | certificate | 0.00 |
| Outbound transfer to the internet | GB after the first 100 GB free | 0.09 |

## `dev` Environment (demo configuration)

### Network

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| NAT gateway (1) | 1 × 730 h × 0.045 | 32.85 |
| Data processed by NAT | 10 GB × 0.045 | 0.45 |
| Public IPv4 (2 for the ALB + 1 for the NAT) | 3 × 730 h × 0.005 | 10.95 |
| Route 53 hosted zone | 1 × 0.50 | 0.50 |
| DNS queries (alias records to the ALB) | No cost | 0.00 |
| Outbound transfer (5 GB) | Within the 100 GB free allowance | 0.00 |
| **Network subtotal** | | **44.75** |

### Compute

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| ALB hours | 730 h × 0.0225 | 16.43 |
| ALB LCUs | 1 LCU × 730 h × 0.008 | 5.84 |
| Fargate vCPU (2 tasks × 0.25 vCPU) | 365 vCPU-h × 0.04048 | 14.78 |
| Fargate memory (2 tasks × 0.5 GB) | 730 GB-h × 0.004445 | 3.24 |
| ECR storage | 5 GB × 0.10 | 0.50 |
| ECS cluster and task definitions | No cost | 0.00 |
| **Compute subtotal** | | **40.79** |

### Database

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| `db.t4g.micro` Single-AZ instance | 730 h × 0.016 | 11.68 |
| gp3 storage 20 GiB | 20 GB × 0.115 | 2.30 |
| Backups (1-day retention, 20 GB) | Within the free allowance equal to provisioned storage | 0.00 |
| Credentials secret | 1 × 0.40 | 0.40 |
| Secrets Manager calls (task startup) | < 2,000 × 0.000005 | 0.01 |
| **Database subtotal** | | **14.39** |

### Authentication

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| Cognito user pool (Essentials plan, < 50 MAU) | Within the 10,000 free MAU | 0.00 |
| **Authentication subtotal** | | **0.00** |

### Observability

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| CloudWatch alarms | 5 alarm metrics × 0.10 | 0.50 |
| Log ingestion | 2 GB × 0.50 | 1.00 |
| Log storage (7-day retention) | ≈ 0.5 GB-month × 0.03 | 0.01 |
| SNS topic and email notifications | < 1,000 free notifications | 0.00 |
| ALB, ECS and RDS metrics | Included at no cost (Container Insights disabled) | 0.00 |
| **Observability subtotal** | | **1.51** |

### `dev` total

| Component | Monthly cost (USD) |
| --- | --- |
| Network | 44.75 |
| Compute | 40.79 |
| Database | 14.39 |
| Authentication | 0.00 |
| Observability | 1.51 |
| **`dev` total** | **101.44** |

## `prod` Environment (production configuration)

Differences from `dev`: 2 NAT gateways (one per AZ), 2 Backend_API tasks, RDS `db.t4g.small` with Multi-AZ, 7-day backup retention and 30-day log retention.

### Network

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| NAT gateways (2) | 2 × 730 h × 0.045 | 65.70 |
| Data processed by NAT | 50 GB × 0.045 | 2.25 |
| Public IPv4 (2 for the ALB + 2 for the NATs) | 4 × 730 h × 0.005 | 14.60 |
| Route 53 hosted zone | 1 × 0.50 | 0.50 |
| Outbound transfer (100 GB) | Within the 100 GB free allowance | 0.00 |
| **Network subtotal** | | **83.05** |

### Compute

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| ALB hours | 730 h × 0.0225 | 16.43 |
| ALB LCUs | 2 LCU × 730 h × 0.008 | 11.68 |
| Fargate vCPU (3 tasks × 0.25 vCPU) | 547.5 vCPU-h × 0.04048 | 22.16 |
| Fargate memory (3 tasks × 0.5 GB) | 1,095 GB-h × 0.004445 | 4.87 |
| ECR storage | 10 GB × 0.10 | 1.00 |
| **Compute subtotal** | | **56.14** |

### Database

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| `db.t4g.small` Multi-AZ instance | 730 h × 0.065 | 47.45 |
| gp3 storage 20 GiB Multi-AZ | 20 GB × 0.230 | 4.60 |
| Backups (7-day retention, 25 GB) | 5 GB above the free allowance × 0.095 | 0.48 |
| Credentials secret | 1 × 0.40 | 0.40 |
| Secrets Manager calls | < 2,000 × 0.000005 | 0.01 |
| **Database subtotal** | | **52.94** |

### Authentication

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| Cognito user pool (Essentials plan, < 500 MAU) | Within the 10,000 free MAU | 0.00 |
| **Authentication subtotal** | | **0.00** |

Sensitivity: the first authentication charge appears once 10,000 MAU are exceeded. At 20,000 MAU it would be 10,000 × 0.015 = 150.00 USD/month.

### Observability

| Item | Calculation | Monthly cost |
| --- | --- | --- |
| CloudWatch alarms | 5 alarm metrics × 0.10 | 0.50 |
| Log ingestion | 10 GB × 0.50 | 5.00 |
| Log storage (30-day retention) | ≈ 10 GB-month × 0.03 | 0.30 |
| SNS topic and email notifications | < 1,000 free notifications | 0.00 |
| **Observability subtotal** | | **5.80** |

### `prod` total

| Component | Monthly cost (USD) |
| --- | --- |
| Network | 83.05 |
| Compute | 56.14 |
| Database | 52.94 |
| Authentication | 0.00 |
| Observability | 5.80 |
| **`prod` total** | **197.93** |

## Demo vs. production comparison

| Component | `dev` (demo) | `prod` (production) | Difference | Source of the difference |
| --- | --- | --- | --- | --- |
| Network | 44.75 | 83.05 | +38.30 | Second NAT gateway with its own IPv4 and more data processed |
| Compute | 40.79 | 56.14 | +15.35 | Third Fargate task and higher LCU consumption |
| Database | 14.39 | 52.94 | +38.55 | `db.t4g.small` with Multi-AZ (instance and storage at double the price) and 7-day backups |
| Authentication | 0.00 | 0.00 | 0.00 | Both within the free Essentials plan |
| Observability | 1.51 | 5.80 | +4.29 | More logs ingested and 30-day retention |
| **Total** | **101.44** | **197.93** | **+96.49** | |

Cost of the full evaluation with both Environments running permanently: ≈ 299 USD/month. Only `dev`, running for one week of preparation and demo: ≈ 24 USD.

## AWS Free Tier effect on `dev`

The `dev` defaults were chosen to fall within the Free Tier for every component where an eligible option exists (Req 12.1). In an account within its first 12 months, the cost of `dev` drops from 101.44 to ≈ 82 USD/month:

| Component | Free Tier allowance | Monthly saving in `dev` |
| --- | --- | --- |
| RDS `db.t4g.micro` Single-AZ | 750 h/month for 12 months (730 h consumed) | 11.68 |
| RDS gp3 storage | 20 GB for 12 months | 2.30 |
| RDS backups | Permanent free allowance equal to provisioned storage (20 GB) | Already counted as 0.00 |
| CloudWatch Logs | 5 GB of ingestion and 5 GB of storage, always free | 1.01 |
| CloudWatch alarms | 10 standard resolution alarms for 12 months | 0.50 |
| Public IPv4 | 750 h/month for 12 months (1 address) | 3.65 |
| Private ECR | 500 MB/month for 12 months | 0.05 |
| Outbound transfer | 100 GB/month, always free | Already counted as 0.00 |
| **Total with Free Tier** | | **≈ 82 USD/month** |

Two caveats about these figures: the Free Tier applies per account, not per Environment, so if `dev` and `prod` share an account the discount is consumed only once; and the 12-month allowances disappear in older accounts, in which case the full 101.44 USD/month table applies.

## Justification for components without a Free Tier option (Req 12.4)

The following `dev` components have no Free Tier eligible alternative that meets the functional requirements. The justification for each selection and its estimated monthly cost is recorded below.

### AWS Fargate — 18.02 USD/month in `dev`

- **Cost**: 14.78 (vCPU) + 3.24 (memory) with 2 tasks of 0.25 vCPU and 0.5 GB, the minimum Fargate size.
- **Why there is no Free Tier option**: Fargate is not part of the Free Tier. The eligible alternative is ECS on EC2 with a `t2.micro`/`t3.micro` instance (750 h/month for 12 months).
- **Justification**: the container requirement mandates Amazon ECS, and Fargate removes operating system patching, cluster scaling and capacity sizing, all operational work that is visible in a 45–60 minute evaluation. A `t3.micro` (2 shared vCPUs, 1 GB) would have to host the four rolling update tasks (`maximum_percent=200`) of two services, which does not fit in 1 GB of memory: at least a `t3.small` would be needed, already outside the Free Tier, plus the cost of the EBS volume.
- **Reduction lever**: moving the tasks to ARM architecture (Graviton) lowers the vCPU and memory price by 20%, from 18.02 to ≈ 14.42 USD/month, with no design changes beyond the image architecture.

### NAT gateway — 44.25 USD/month in `dev` (36.95 for egress alone)

- **Cost**: 32.85 (hourly) + 0.45 (10 GB processed) + 3.65 (its public IPv4) = 36.95 for the NAT; the rest of the network line is the two ALB IPv4 addresses.
- **Why there is no Free Tier option**: NAT gateway is not part of the Free Tier and is the most expensive component of `dev`.
- **Justification**: the ECS tasks live in private subnets without a public IP (Req 1.3) and need egress to pull images from ECR, write to CloudWatch Logs and resolve secrets. It is already at its minimum functional value: a single NAT gateway in `dev` (Req 12.3), versus 2 in `prod`.
- **Alternatives evaluated**:
  - `egress_mode="endpoints"`: removes the NAT and uses VPC endpoints (ECR api/dkr, CloudWatch Logs, Secrets Manager, plus the S3 gateway endpoint, which is free). The 4 interface endpoints across 2 AZs cost 8 × 730 h × 0.010 = 58.40 USD/month, more expensive than one NAT gateway. It is the right option when the goal is to remove every route to the internet, not when the goal is to reduce cost.
  - NAT instance on `t3.micro`: Free Tier eligible, but it shifts patching, high availability and the bandwidth ceiling onto the Operator.
  - **Reduction lever**: destroying the `dev` Environment when it is not in use (see `docs/teardown.md`) saves the most, because the charge is hourly whether traffic exists or not.

### Application Load Balancer — 22.27 USD/month in `dev`

- **Cost**: 16.43 (hours) + 5.84 (1 LCU) + 7.30 (its 2 public IPv4 addresses, one per AZ) = 29.57 if the addresses are attributed to it; 22.27 without them.
- **Why there is no Free Tier option**: Elastic Load Balancing load balancers are not part of the Free Tier.
- **Justification**: the public entry point needs TLS termination with an ACM certificate, a 301 redirect from HTTP to HTTPS and path-based routing (`/api/*` to the Backend_API, everything else to the SSR Frontend). The design already uses **a single shared ALB** per Environment instead of one per service, which would double this cost. Rejected alternatives: API Gateway HTTP API (per-request billing, but a poorer fit for SSR and without equivalent target group health checks) and exposing the tasks with public IPs (that would break the network isolation of Req 1.3 and would not provide managed TLS).

### Other components without Free Tier (smaller amounts)

| Component | Monthly cost in `dev` | Justification |
| --- | --- | --- |
| ALB public IPv4 addresses | 7.30 | Inherent to an `internet-facing` load balancer across 2 AZs; they are billed as long as a public entry point exists |
| Secrets Manager (1 secret) | 0.41 | The Database credentials are generated and rotated outside the IaC (Req 4.4); storing them in Parameter Store `SecureString` (no cost) does not provide the native integration of `Credentials.from_generated_secret` with RDS nor ARN-based resolution in the container definition |
| Route 53 hosted zone | 0.50 | Required for DNS validation of the ACM certificate and the Environment alias record (Req 3.2); queries against alias records pointing to the ALB are not billed |
| CloudWatch alarms (5 metrics) | 0.50 | Free up to 10 alarms during the first 12 months; beyond that period, 0.50 USD is the cost of the alerting channel required by Reqs 9.3–9.5 |
| Log ingestion and storage | 1.01 | Free up to 5 GB/month; the overage depends on the application log volume, not on the design |

## Cost reduction levers

Ordered by saving against the `dev` total:

| Lever | How it is applied | Estimated saving |
| --- | --- | --- |
| Destroy the Environment when not in use | `cdk destroy` following `docs/teardown.md` | Up to 100% (≈ 3.34 USD/day in `dev`) |
| Shut the services down without destroying the network | `desired_count=0` on both services | 18.02 USD/month (Fargate) |
| Move the tasks to Graviton (ARM) | `arm64` images and ARM `runtime_platform` in the task definition | ≈ 3.60 USD/month in `dev`, ≈ 5.40 in `prod` |
| Reduce log retention in `prod` | `log_retention_days` from 30 to 7 | ≈ 0.23 USD/month |
| Drop the second NAT gateway in `prod` | `nat_gateways=1` (loses per-AZ failure isolation for egress) | 36.50 USD/month |
| Multi-AZ only in `prod` | Already the default (`db_multi_az=False` in `dev`) | 13.98 USD/month avoided in `dev` |

The last two are availability decisions, not optimizations: reducing them in `prod` degrades tolerance to the loss of an Availability Zone.

## How to verify actual spend

1. Enable Cost Explorer and group by the `Environment` tag. The global tagging (`Project`, `Environment`, `ManagedBy`) applied by `infra/app.py` makes it possible to separate `dev` and `prod` spend within the same account.
2. Create an AWS Budgets budget with an alert at 80% of the Environment's estimated total (≈ 80 USD for `dev`, ≈ 160 USD for `prod`).
3. Review Public IP Insights (IPAM) to detect orphaned public IPv4 addresses after a partial teardown.
4. When the evaluation ends, follow `docs/teardown.md` and verify that no resources with residual cost remain (ECR images, RDS snapshots, log groups and CDK bootstrap resources).
