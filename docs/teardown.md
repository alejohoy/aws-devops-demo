# Environment teardown

Procedure to completely destroy the Infrastructure of an Environment (`dev` or `prod`), clear the resources that block deletion, deal with the ones that survive `cdk destroy` and verify that nothing keeps generating cost (Reqs 11.4, 12.6).

Everything below is destructive. Read section [2. Before you start](#2-before-you-start) before running the first command, and treat `prod` as production: destroying its Environment deletes the Database instance (leaving only the final snapshot) and every user registered in its Cognito user pool.

---

## 1. What the IaC already decides for you

The removal policies are not uniform: the IaC keeps in `prod` what is useful for an audit or a rollback, and deletes in every other Environment everything that would leave residual cost (Req 12.6). Knowing this table up front explains why the same `cdk destroy` behaves differently in each Environment.

| Resource | `dev` | `prod` | Defined in |
|---|---|---|---|
| ECR repositories `awsdemo/{env}/backend-api` and `awsdemo/{env}/frontend` | Deleted, **including their images** (`EmptyOnDelete: true`) | **Retained** (`RETAIN`, without `empty_on_delete`) | `infra/stacks/repository_stack.py` |
| RDS instance `awsdemo-{env}-postgres` | Deleted, automated backups included (`delete_automated_backups=True`) | Deleted **after a final snapshot** (`removal_policy=SNAPSHOT`) | `infra/stacks/database_stack.py` |
| RDS deletion protection | `False` (configurable) | **`True`, enforced during normalization** | `infra/config/validation.py` |
| Credentials secret `awsdemo/{env}/database` | Scheduled for deletion (recovery window) | Scheduled for deletion (recovery window) | `infra/stacks/database_stack.py` |
| Application log groups `/awsdemo/{env}/backend-api` and `/awsdemo/{env}/frontend` | Deleted | **Retained** (`RETAIN`) | `infra/app_constructs/ecs_web_service.py` |
| Cognito user pool `awsdemo-{env}-users` | Deleted | **Retained** (`RETAIN`) | `infra/stacks/auth_stack.py` |
| Parameter_Store parameters under `/awsdemo/{env}/` (`backend-api-url`, `cognito-user-pool-id`, `cognito-client-id`, `aws-region`) | Deleted | Deleted | `infra/app_constructs/environment_parameters.py`, created by `infra/stacks/compute_stack.py` |
| VPC, NAT gateways, elastic IPs, ALB, ECS cluster and services, target groups, ACM certificate, Route 53 records, alarms and SNS topic | Deleted | Deleted | `infra/stacks/network_stack.py`, `infra/stacks/compute_stack.py`, `infra/stacks/observability_stack.py` |

The hourly-billed resources (NAT gateways, elastic IPs, ALB, Fargate tasks, RDS instance) are deleted in **both** Environments. What `prod` retains is storage: images, snapshots and logs.

The Environment's non-sensitive configuration lives in the four Parameter_Store parameters listed above, created by the `compute` stack under the prefix `/awsdemo/{env}/`. They are ordinary CloudFormation resources with the default removal policy, so `cdk destroy awsdemo-$ENV_NAME-compute` deletes them in both Environments. The important caveat is scope: `cdk destroy` only deletes the parameters **the stacks created**. Any parameter an Operator added by hand under the same prefix (for instance while changing a value, following the procedure in [`deployment-strategy.md`](deployment-strategy.md)) is not part of the template, so CloudFormation never sees it and it survives the teardown — which is why section 6 verifies the prefix explicitly.

---

## 2. Before you start

1. **Point at the right Environment and account.** A wrong `ENV_NAME` destroys the other Environment.

   ```bash
   export AWS_REGION=us-east-1
   export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
   export ENV_NAME=dev            # or prod
   aws sts get-caller-identity     # confirm account and principal
   ```

2. **Stop the CI_CD_Pipeline from redeploying behind you.** A push to `main` runs the pipeline and recreates the `dev` Environment. Merge nothing while tearing down, or disable the workflow in the repository's Actions tab.

3. **Rescue anything you need to keep.** After the teardown, application data only survives as an RDS snapshot in `prod`; in `dev` nothing survives. If you need data, take a manual snapshot first:

   ```bash
   aws rds create-db-snapshot \
     --db-instance-identifier awsdemo-$ENV_NAME-postgres \
     --db-snapshot-identifier awsdemo-$ENV_NAME-manual-$(date +%Y%m%d)
   ```

4. **Have the same tooling as for deployment** (`cdk`, `aws`, Python virtualenv in `infra/`), because `cdk destroy` synthesizes the application before deleting:

   ```bash
   cd infra
   source .venv/bin/activate
   ```

---

## 3. Destruction order

Stack deletion is the reverse of deployment. CloudFormation refuses to delete a stack whose outputs are imported by another one, so the order is not optional:

```
observability  →  compute  →  database  →  auth · repository · network
```

- `observability` reads the ALB, the target group and the RDS instance, so it goes first.
- `compute` imports the VPC and security groups from `network`, the repositories from `repository`, the user pool from `auth` and the secret ARN from `database`, so it goes before all four.
- `database` imports the VPC and the database security group from `network`.
- `auth`, `repository` and `network` have no dependents once `compute` is gone and can be deleted in any order.

**CDK resolves this order for you** from the same dependency graph it uses to deploy (`infra/app.py`). One command is enough:

```bash
cdk destroy "awsdemo-$ENV_NAME-*"
```

It asks for confirmation per stack (`--force` skips the prompts). If you prefer to see each step, or if a stack fails and you need to retry from a specific point, do it explicitly:

```bash
cdk destroy awsdemo-$ENV_NAME-observability
cdk destroy awsdemo-$ENV_NAME-compute
cdk destroy awsdemo-$ENV_NAME-database
cdk destroy awsdemo-$ENV_NAME-auth
cdk destroy awsdemo-$ENV_NAME-repository
cdk destroy awsdemo-$ENV_NAME-network
```

Expect roughly 20–30 minutes end to end. The slow stages are the deletion of the ECS services (task draining plus ALB deregistration), the RDS instance (plus a few minutes for the final snapshot in `prod`) and the release of the NAT gateways and their elastic IPs.

Watch progress with:

```bash
aws cloudformation describe-stacks \
  --query "Stacks[?starts_with(StackName, 'awsdemo-$ENV_NAME-')].[StackName,StackStatus]" \
  --output table
```

A stack in `DELETE_FAILED` names the offending resource in its events; section 4 covers the cases that produce it:

```bash
aws cloudformation describe-stack-events --stack-name awsdemo-$ENV_NAME-database \
  --query "StackEvents[?ResourceStatus=='DELETE_FAILED'].[LogicalResourceId,ResourceStatusReason]" \
  --output table
```

---

## 4. Resources that block deletion

### 4.1 RDS deletion protection (`prod`)

`infra/config/validation.py` **forces** `db_deletion_protection = True` in `prod`, whatever the value declared in `infra/config/environments.py`. That is deliberate: no code change can make a `prod` Database deletable by accident. The consequence is that `cdk destroy awsdemo-prod-database` fails with `Cannot delete protected DB Instance` until an Operator disables the protection explicitly:

```bash
aws rds modify-db-instance \
  --db-instance-identifier awsdemo-prod-postgres \
  --no-deletion-protection --apply-immediately

aws rds describe-db-instances --db-instance-identifier awsdemo-prod-postgres \
  --query "DBInstances[0].DeletionProtection"        # must return false
```

Then re-run `cdk destroy awsdemo-prod-database`. The change is out-of-band drift: any later `cdk deploy` of the stack restores the protection.

### 4.2 The `SNAPSHOT` policy and the final backup (`prod`)

`prod` deploys the instance with `removal_policy=SNAPSHOT`, so CloudFormation takes a **final snapshot before deleting it** (Req 4.7). This adds a few minutes to the stack deletion and leaves a manual snapshot in the account, which is what pays for the ability to restore the Environment. Find it with:

```bash
aws rds describe-db-snapshots --snapshot-type manual \
  --query "DBSnapshots[?DBInstanceIdentifier=='awsdemo-prod-postgres'].[DBSnapshotIdentifier,SnapshotCreateTime,AllocatedStorage]" \
  --output table
```

Manual snapshots are **never** deleted by `cdk destroy`: they persist until an Operator removes them (section 7). In `dev` there is no final snapshot and `delete_automated_backups=True` removes the automated ones along with the instance.

### 4.3 Images in the Container_Registry (`prod`)

- In `dev` the repositories are created with `EmptyOnDelete: true`: ECR empties them and deletes them with the stack, no manual step needed.
- In `prod` they carry `RETAIN` and **no** `empty_on_delete`, so `cdk destroy awsdemo-prod-repository` deletes the stack but leaves both repositories with their images, still available for an audit or to redeploy a previous version. Nothing blocks the teardown; the images stay behind as residual storage cost.

The one case where images do block deletion is deleting the repository by hand while it still holds images: `aws ecr delete-repository` fails without `--force`. Section 7 has the command.

### 4.4 Retained resources block a later redeploy with the same name

Because `prod` retains resources that keep their original names, redeploying the `prod` Environment from scratch collides with them: CloudFormation tries to create an ECR repository, a log group and a user pool that already exist and fails with `already exists`. Either delete them beforehand (section 7) or import them into the new stack. In `dev` this does not happen.

The credentials secret is a variant of the same problem: it is deleted with a recovery window, and Secrets Manager keeps the name `awsdemo/{env}/database` reserved while the window is open. Redeploying the Environment during that period fails until the secret is force-deleted:

```bash
aws secretsmanager delete-secret --secret-id awsdemo/$ENV_NAME/database \
  --force-delete-without-recovery
```

### 4.5 Two edge cases worth recognizing

- **VPC with orphaned network interfaces.** If the `network` stack is deleted before the ECS tasks are gone, the subnets still hold Fargate ENIs and the deletion fails with `has dependencies`. Respecting the order in section 3 avoids it; if it happens, wait for `compute` to finish deleting and retry.
- **ACM certificate in use.** The certificate cannot be deleted while a listener references it. It lives in the same `compute` stack as the listener, so CloudFormation orders it correctly by itself; it only becomes an issue if the certificate was attached to something outside the IaC.

---

## 5. What persists after `cdk destroy`

| Resource | Environment | Residual cost | Why it survives |
|---|---|---|---|
| ECR repositories and their images | `prod` | ECR storage (0.10 USD/GB-month; ≈ 1 USD/month for 10 GB) | `RETAIN` for audit and rollback |
| Final RDS snapshot | `prod` | Snapshot storage (0.095 USD/GB-month above the free allowance) | `removal_policy=SNAPSHOT` (Req 4.7) |
| Manual snapshots taken by the Operator | Both | Same as above | Manual snapshots are never deleted by CloudFormation |
| Log groups `/awsdemo/prod/*` | `prod` | Storage (0.03 USD/GB-month), decreasing as the 30-day retention expires | `RETAIN` for incident investigation |
| Cognito user pool `awsdemo-prod-users` | `prod` | None below 10,000 MAU | `RETAIN`: it holds the registered users |
| Secret `awsdemo/{env}/database` | Both | None once the recovery window closes and the secret disappears | Secrets Manager applies a recovery window instead of deleting immediately |
| Parameter_Store parameters created **by hand** under `/awsdemo/{env}/` | Both | None: the Standard tier is free | They are not CloudFormation resources, so `cdk destroy` never deletes them; they keep the configuration of a decommissioned Environment in the account |
| Route 53 hosted zone | Both | 0.50 USD/month | It is **not** created by the IaC: it pre-exists and is referenced by `hosted_zone_id` |
| CDK bootstrap resources (`CDKToolkit` stack) | Account/region | Cents of S3 storage | Shared by every Environment; deleting them breaks any future `cdk deploy` in the account |
| CloudWatch metrics already ingested | Both | None | Metrics expire on their own; they are not billed as storage |

Anything not in this table is deleted by `cdk destroy`, including every hourly-billed resource. The `Project` and `Environment` tags survive on the retained resources, which is what makes the verification in the next section work.

---

## 6. Verifying that no resource keeps generating cost

Run these checks after every stack reaches `DELETE_COMPLETE`. Each one targets a resource that bills by the hour or by stored volume.

| # | Check | Command | Expected result |
|---|---|---|---|
| 1 | No stacks left for the Environment | `aws cloudformation describe-stacks --query "Stacks[?starts_with(StackName, 'awsdemo-$ENV_NAME-')].[StackName,StackStatus]" --output table` | Empty (or every entry in `DELETE_COMPLETE`) |
| 2 | No NAT gateways | `aws ec2 describe-nat-gateways --filter Name=state,Values=available --query "NatGateways[].[NatGatewayId,VpcId]" --output table` | None belonging to the Environment's VPC |
| 3 | No elastic IPs | `aws ec2 describe-addresses --query "Addresses[].[PublicIp,AssociationId]" --output table` | No address left over from the NAT gateways |
| 4 | No load balancers | `aws elbv2 describe-load-balancers --query "LoadBalancers[?starts_with(LoadBalancerName, 'awsdemo-$ENV_NAME')].LoadBalancerName" --output table` | Empty |
| 5 | No Fargate tasks or cluster | `aws ecs list-clusters --query "clusterArns[?contains(@, 'awsdemo-$ENV_NAME')]"` | Empty |
| 6 | No RDS instance | `aws rds describe-db-instances --query "DBInstances[?starts_with(DBInstanceIdentifier, 'awsdemo-$ENV_NAME')].[DBInstanceIdentifier,DBInstanceStatus]" --output table` | Empty |
| 7 | Only the expected snapshots | `aws rds describe-db-snapshots --query "DBSnapshots[?starts_with(DBInstanceIdentifier, 'awsdemo-$ENV_NAME')].[DBSnapshotIdentifier,SnapshotType,AllocatedStorage]" --output table` | Empty in `dev`; only the final snapshot in `prod` |
| 8 | ECR images | `aws ecr describe-repositories --query "repositories[?starts_with(repositoryName, 'awsdemo/$ENV_NAME/')].repositoryName" --output table` | Empty in `dev`; the two retained repositories in `prod` |
| 9 | Log groups | `aws logs describe-log-groups --log-group-name-prefix /awsdemo/$ENV_NAME --query "logGroups[].[logGroupName,storedBytes]" --output table` | Empty in `dev`; the two retained groups in `prod` |
| 10 | Secret in its recovery window | `aws secretsmanager list-secrets --include-planned-deletion --query "SecretList[?Name=='awsdemo/$ENV_NAME/database'].[Name,DeletedDate]" --output table` | Absent, or present with a `DeletedDate` (scheduled deletion) |
| 11 | The VPC is gone | `aws ec2 describe-vpcs --filters Name=tag:Environment,Values=$ENV_NAME --query "Vpcs[].VpcId" --output table` | Empty |
| 12 | No Parameter_Store parameters left under the Environment's prefix | `aws ssm get-parameters-by-path --path /awsdemo/$ENV_NAME/ --recursive --query "Parameters[].[Name,Type,LastModifiedDate]" --output table` | Empty: the four parameters go with the `compute` stack, so anything still listed was created by hand |
| 13 | Catch-all by tag | `aws resourcegroupstaggingapi get-resources --tag-filters Key=Environment,Values=$ENV_NAME --query "ResourceTagMappingList[].ResourceARN" --output table` | Only the resources retained on purpose (section 5) |

Check 12 is not about cost: parameters in the **Standard tier are free**, with no charge for storage or for the API calls the tasks made. It is about leaving the configuration of a decommissioned Environment behind — endpoints, user pool and app client IDs that no longer exist, and that a later redeploy would happily read as if they were current. It is also the one check the catch-all cannot replace: a parameter created by hand carries none of the IaC tags, so it never appears in check 13. Delete whatever it lists (section 7). The CDK bootstrap parameter lives under `/cdk-bootstrap/`, outside the Environment's prefix, so it is correctly out of scope here.

Check 13 is the one that catches anything the previous twelve miss: every resource created by the IaC carries `Project`, `Environment` and `ManagedBy` (Req 8.7), so whatever appears there and is not in the section 5 table was left behind.

Two extra checks worth running when the account is shared:

- **Public IPv4 addresses.** Public IP Insights (VPC → IPAM) lists in-use addresses in the account and exposes orphans after a partial teardown.
- **Actual spend.** Cost Explorer filtered by `Environment` must flatten out to zero (except for the retained storage) within 24–48 hours; billing data is not immediate. A budget with an alert, as described in [`costs.md`](costs.md), is what tells you if something was missed.

---

## 7. Deleting the resources retained on purpose

Only for when the Environment will not come back: `prod` is retaining these resources so a previous version can be audited or restored, and deleting them is irreversible.

```bash
# Container_Registry: --force also deletes the images it still holds
aws ecr delete-repository --repository-name awsdemo/prod/backend-api --force
aws ecr delete-repository --repository-name awsdemo/prod/frontend   --force

# Final and manual RDS snapshots (this is the point of no return for the data)
aws rds delete-db-snapshot --db-snapshot-identifier <snapshot-id>

# Application log groups
aws logs delete-log-group --log-group-name /awsdemo/prod/backend-api
aws logs delete-log-group --log-group-name /awsdemo/prod/frontend

# Cognito user pool: deletes every registered user
aws cognito-idp delete-user-pool --user-pool-id <pool-id>

# Credentials secret, with no recovery window (frees the name for a redeploy)
aws secretsmanager delete-secret --secret-id awsdemo/prod/database \
  --force-delete-without-recovery

# Parameters left under the Environment's prefix by check 12 (created by hand,
# so cdk destroy left them behind). Deletion is immediate, with no recovery.
aws ssm delete-parameters --names /awsdemo/prod/backend-api-url /awsdemo/prod/aws-region
```

The **Route 53 hosted zone** is not managed by the IaC. The alias records for the Environment's domain are deleted with the `compute` stack, but the zone itself keeps costing 0.50 USD/month until you delete it in Route 53 (only if no other Environment or service depends on it).

The **CDK bootstrap resources** are shared by every Environment in the account and region. Delete them only when you are done with the account entirely, and in this order, because the assets bucket is versioned and CloudFormation cannot delete a non-empty bucket:

```bash
aws s3 rm s3://cdk-hnb659fds-assets-$AWS_ACCOUNT_ID-$AWS_REGION --recursive
aws cloudformation delete-stack --stack-name CDKToolkit
```

That removes the assets bucket, the bootstrap ECR repository, the version SSM parameter and the deployment roles. Any later `cdk deploy` in the account requires running `cdk bootstrap` again.

---

## 8. If you only want to stop paying for a while

A full teardown is the biggest saving (≈ 3.34 USD/day in `dev`), but it costs 20–30 minutes to destroy plus another 20–30 to bring back. Cheaper intermediate options, in decreasing order of saving, are listed in the [cost reduction levers](costs.md#cost-reduction-levers) of `costs.md`. The most useful during an evaluation is scaling both services to zero (`desired_count=0`), which stops the Fargate charge and keeps the network, the ALB and the Database in place, so the Environment comes back in a single `cdk deploy`.
