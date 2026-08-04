"""Reusable ECS Fargate web service construct (Req 6.3).

Encapsulates the pattern shared by the Frontend and the Backend_API, so the
compute stack instantiates the same construct twice, varying only its
parameters:

- Fargate task definition with CPU and memory parameterized per Environment
  (Req 12.3) and a single application container.
- ECS service with a parameterized ``desired_count`` (Req 2.5), rolling update
  (``min_healthy_percent=100``, ``max_healthy_percent=200``) and a deployment
  circuit breaker with automatic rollback (Reqs 10.4, 10.5).
- Target group with a parameterized health check (path, interval and
  consecutive failure threshold): ECS automatically replaces tasks that exceed
  the threshold until the configured count is restored (Reqs 2.4, 2.6).
- Dedicated log group ``/{project}/{environment}/{component}`` with a
  parameterized retention, fed by the ``awslogs`` driver (Reqs 9.1, 9.6).
- Dedicated, least-privilege IAM task role per component and Environment (Req 8.1).
- A single injection mechanism for all externalized configuration: the container
  definition's ``secrets`` field, which carries **references by ARN and never
  values** (Reqs 2.2, 2.3, 3.3, 8.2, 13.3). It accepts both sources
  interchangeably:

  - ``ecs.Secret.from_secrets_manager(secret, field)`` for the sensitive values
    of the Environment (Database credentials) held in Secrets_Manager (Req 4.4).
  - ``ecs.Secret.from_ssm_parameter(parameter)`` for the non-sensitive
    per-Environment values published in Parameter_Store (Reqs 13.1, 13.3).

  In both cases the synthesized template holds only the ARN (the entry lands in
  the container definition's ``Secrets[].ValueFrom``); the ECS agent resolves
  the value when the task starts and hands it to the container as an ordinary
  environment variable. The container cannot tell the two sources apart, so the
  Sample_Application code is unchanged: it keeps reading plain environment
  variables and issues no Secrets_Manager or Parameter_Store API call, and
  therefore needs no AWS SDK dependency (Req 13.7). If a referenced parameter
  or secret is missing or unreadable, the ECS agent fails the task start and
  records the reason in the service events without exposing the value
  (Req 13.8).
- The ``environment`` field is reserved for the structural values that stay
  literal in the template (the Environment name, the listening port, the *name*
  of the secret used by the fail-fast startup): everything that is configuration
  an Operator may want to change without an IaC deployment travels through
  ``secrets`` instead (Reqs 13.3, 13.6).

The construct does not create the cluster, the load balancer or the listener
rules: it receives the cluster and exposes ``service`` and ``target_group`` as
public attributes so the compute stack can attach them to its listeners.
"""

from collections.abc import Mapping, Sequence

from aws_cdk import Duration, RemovalPolicy
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from constructs import Construct

from config.environments import EnvironmentConfig

#: Percentages of the native ECS rolling update (Req 10.4): healthy capacity is
#: never withdrawn before the new version is available.
MIN_HEALTHY_PERCENT = 100
MAX_HEALTHY_PERCENT = 200

#: Consecutive successful checks required to consider a new task healthy.
HEALTHY_THRESHOLD_COUNT = 2

#: Grace period before health evaluation starts on a freshly started task.
HEALTH_CHECK_GRACE_PERIOD = Duration.seconds(60)

#: Wait before terminating a task removed from the target group; bounds the
#: duration of the rolling update and of the circuit breaker rollback (Req 10.5).
DEREGISTRATION_DELAY = Duration.seconds(30)

#: Maximum health check response time, in seconds. The load balancer requires
#: it to be strictly lower than the interval.
HEALTH_CHECK_TIMEOUT_SECONDS = 5

#: Maximum length AWS allows for a target group name.
MAX_TARGET_GROUP_NAME_LENGTH = 32

#: Name of the production Environment (logs retained after destroy).
PROD_ENV_NAME = "prod"

#: Log retentions supported by CloudWatch Logs, in days.
_LOG_RETENTIONS: dict[int, logs.RetentionDays] = {
    1: logs.RetentionDays.ONE_DAY,
    3: logs.RetentionDays.THREE_DAYS,
    5: logs.RetentionDays.FIVE_DAYS,
    7: logs.RetentionDays.ONE_WEEK,
    14: logs.RetentionDays.TWO_WEEKS,
    30: logs.RetentionDays.ONE_MONTH,
    60: logs.RetentionDays.TWO_MONTHS,
    90: logs.RetentionDays.THREE_MONTHS,
    120: logs.RetentionDays.FOUR_MONTHS,
    150: logs.RetentionDays.FIVE_MONTHS,
    180: logs.RetentionDays.SIX_MONTHS,
    365: logs.RetentionDays.ONE_YEAR,
    400: logs.RetentionDays.THIRTEEN_MONTHS,
    545: logs.RetentionDays.EIGHTEEN_MONTHS,
    731: logs.RetentionDays.TWO_YEARS,
    1096: logs.RetentionDays.THREE_YEARS,
    1827: logs.RetentionDays.FIVE_YEARS,
    3653: logs.RetentionDays.TEN_YEARS,
}


def resolve_log_retention(days: int) -> logs.RetentionDays:
    """Map a retention in days to the nearest supported constant, rounding up.

    The configuration expresses retention in days (Req 9.6); CloudWatch Logs
    only accepts a discrete set of values, so the first value that loses no
    information relative to the request is selected.
    """
    for allowed_days in sorted(_LOG_RETENTIONS):
        if days <= allowed_days:
            return _LOG_RETENTIONS[allowed_days]
    return logs.RetentionDays.INFINITE


class EcsWebService(Construct):
    """Containerized web service (Fargate + target group) for one component.

    Configuration is injected through two disjoint keyword arguments:

    - ``secrets``: the single mechanism for all externalized configuration
      (Reqs 8.2, 13.3). Every entry is an ``ecs.Secret`` built either with
      ``from_secrets_manager`` (Secrets_Manager) or with ``from_ssm_parameter``
      (Parameter_Store); both end up in the container definition's ``Secrets``
      field as an ARN reference and are resolved by the ECS agent at task start.
      Registering an entry here is also what grants the read permission: CDK
      calls ``grant_read`` on every ``ecs.Secret`` against the execution role of
      this task definition, scoped to the exact referenced ARN, so no additional
      permission is needed here (see :meth:`_create_execution_role`).
    - ``environment``: the structural values that stay literal in the template.

    A key may appear in only one of the two: ECS rejects a container definition
    that declares the same variable name twice, so the collision is reported at
    synthesis time (Req 6.9).

    Public attributes consumed by the compute and observability stacks:

    - ``service``: the Fargate service, to attach scaling or dependencies.
    - ``target_group``: the target group with the parameterized health check, to
      register it in a load balancer listener rule.
    - ``task_definition``, ``container``, ``task_role``, ``execution_role`` and
      ``log_group``: to grant extra permissions or create alarms.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: EnvironmentConfig,
        component: str,
        cluster: ecs.ICluster,
        image: ecs.ContainerImage,
        container_port: int,
        desired_count: int,
        security_group: ec2.ISecurityGroup,
        vpc_subnets: ec2.SubnetSelection | None = None,
        health_check_path: str | None = None,
        environment: Mapping[str, str] | None = None,
        secrets: Mapping[str, ecs.Secret] | None = None,
        task_role_statements: Sequence[iam.PolicyStatement] | None = None,
    ) -> None:
        super().__init__(scope, construct_id)

        self.config = config
        self.component = component
        self.container_port = container_port
        self.health_check_path = health_check_path or config.health_check_path

        self.environment: dict[str, str] = dict(environment or {})
        self.secrets: dict[str, ecs.Secret] = dict(secrets or {})
        self._reject_duplicate_variables()

        prefix = f"{config.project}-{config.env_name}-{component}"

        self.log_group = self._create_log_group()
        self.task_role = self._create_task_role(prefix, task_role_statements)
        self.execution_role = self._create_execution_role(prefix)

        self.task_definition = ecs.FargateTaskDefinition(
            self,
            "TaskDefinition",
            family=prefix,
            # CPU and memory parameterized per Environment: dev uses the
            # minimum Fargate values to keep cost down (Req 12.3).
            cpu=config.task_cpu,
            memory_limit_mib=config.task_memory,
            task_role=self.task_role,
            execution_role=self.execution_role,
        )

        self.container = self.task_definition.add_container(
            "Container",
            container_name=component,
            image=image,
            # Reserved for the structural values that stay literal in the
            # template; per-Environment configuration goes through ``secrets``
            # so an Operator can change it without an IaC deployment
            # (Reqs 13.3, 13.6).
            environment=self.environment,
            # Single injection mechanism for all externalized configuration,
            # from either source (Secrets_Manager for the sensitive values,
            # Parameter_Store for the non-sensitive ones). Only the ARN reaches
            # the template: the ECS agent resolves each value when the task
            # starts and exposes it to the container as a plain environment
            # variable, so the Sample_Application makes no AWS API call
            # (Reqs 2.2, 4.4, 8.2, 13.3, 13.7).
            # Adding the entries here is also what grants the read permission:
            # CDK calls ``grant_read`` on every ``ecs.Secret`` against the
            # execution role of this task definition, scoped to the exact
            # referenced ARN, which is what lets the ECS agent resolve the
            # values at task start (Reqs 8.1, 8.2, 13.3). No explicit grant is
            # issued here: it would only duplicate that statement.
            secrets=self.secrets,
            logging=ecs.LogDrivers.aws_logs(
                stream_prefix=component,
                log_group=self.log_group,
            ),
            port_mappings=[
                ecs.PortMapping(
                    container_port=container_port,
                    protocol=ecs.Protocol.TCP,
                )
            ],
        )

        self.service = ecs.FargateService(
            self,
            "Service",
            service_name=prefix,
            cluster=cluster,
            task_definition=self.task_definition,
            # Instance count parameterized per Environment (Req 2.5).
            desired_count=desired_count,
            # Tasks without public IPs, in the private application subnets
            # (Reqs 1.3, 1.5).
            assign_public_ip=False,
            vpc_subnets=vpc_subnets,
            security_groups=[security_group],
            # Rolling update with no loss of healthy capacity (Req 10.4).
            min_healthy_percent=MIN_HEALTHY_PERCENT,
            max_healthy_percent=MAX_HEALTHY_PERCENT,
            # If the new version fails its health checks, ECS stops the
            # deployment and restores the previous version (Req 10.5).
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            health_check_grace_period=HEALTH_CHECK_GRACE_PERIOD,
            enable_ecs_managed_tags=True,
            propagate_tags=ecs.PropagatedTagSource.SERVICE,
        )

        self.target_group = self._create_target_group(cluster.vpc, prefix)
        # Registering the service in the target group makes the replacement of
        # unhealthy tasks automatic, with no manual intervention (Req 2.4).
        self.service.attach_to_application_target_group(self.target_group)

    # ------------------------------------------------------------------
    # Configuration injection
    # ------------------------------------------------------------------
    def _reject_duplicate_variables(self) -> None:
        """Fail fast if a variable is declared as both a literal and a reference.

        ``environment`` and ``secrets`` feed the same container variable
        namespace, so a name present in both is ambiguous and ECS rejects the
        task definition. Reporting it during synthesis keeps the split explicit:
        each externalized value lives in ``secrets`` only, and each structural
        value in ``environment`` only (Reqs 6.9, 13.3).
        """
        duplicates = sorted(self.environment.keys() & self.secrets.keys())
        if duplicates:
            raise ValueError(
                f"Component '{self.component}' of Environment "
                f"'{self.config.env_name}' declares "
                f"{', '.join(duplicates)} in both 'environment' and 'secrets'; "
                "each variable must be either a literal value or a reference by "
                "ARN, never both."
            )

    # ------------------------------------------------------------------
    # Observability
    # ------------------------------------------------------------------
    def _create_log_group(self) -> logs.LogGroup:
        """Create the component's dedicated log group (Reqs 9.1, 9.6)."""
        # In prod the logs are kept after the stack is destroyed so incidents
        # can be investigated; in every other Environment they are deleted to
        # avoid leaving residual cost (Req 12.6).
        is_prod = self.config.env_name == PROD_ENV_NAME

        return logs.LogGroup(
            self,
            "LogGroup",
            log_group_name=(
                f"/{self.config.project}/{self.config.env_name}/{self.component}"
            ),
            retention=resolve_log_retention(self.config.log_retention_days),
            removal_policy=RemovalPolicy.RETAIN if is_prod else RemovalPolicy.DESTROY,
        )

    # ------------------------------------------------------------------
    # Task identity
    # ------------------------------------------------------------------
    def _create_task_role(
        self,
        prefix: str,
        statements: Sequence[iam.PolicyStatement] | None,
    ) -> iam.Role:
        """Create the component's dedicated task role (Req 8.1).

        The role starts with no permissions: each component receives only the
        statements it needs over resources of its own Environment, with no broad
        managed policies.
        """
        role = iam.Role(
            self,
            "TaskRole",
            role_name=f"{prefix}-task",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            description=(
                f"Task role for {self.component} in Environment "
                f"{self.config.env_name}"
            ),
        )
        for statement in statements or ():
            role.add_to_principal_policy(statement)
        return role

    def _create_execution_role(self, prefix: str) -> iam.Role:
        """Create the ECS agent's dedicated execution role (Req 8.1).

        No managed policies are attached: CDK adds only the specific permissions
        needed to pull the image from the Environment's ECR repository, write to
        the component's log group and read the injected secrets, each scoped to
        its own resource.

        That includes the entries of ``secrets`` from both sources: when the
        container definition is created, CDK calls ``grant_read`` on every
        ``ecs.Secret`` against this role, which yields, per referenced resource
        and scoped to its own ARN:

        - ``secretsmanager:GetSecretValue`` and ``secretsmanager:DescribeSecret``
          for an ``ecs.Secret.from_secrets_manager`` entry;
        - ``ssm:GetParameter``, ``ssm:GetParameters``, ``ssm:GetParameterHistory``
          and ``ssm:DescribeParameters`` for an ``ecs.Secret.from_ssm_parameter``
          entry.

        No explicit grant is added here: doing so would only duplicate a
        statement CDK already scopes to the exact resource, and a hand-written
        one would risk being broader than the parameter actually referenced
        (Reqs 8.1, 8.2, 13.3). The per-Environment path statement of the *task*
        role is a separate concern and belongs to the caller (Req 13.5).
        """
        return iam.Role(
            self,
            "ExecutionRole",
            role_name=f"{prefix}-execution",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            description=(
                f"Execution role for {self.component} in Environment "
                f"{self.config.env_name}"
            ),
        )

    # ------------------------------------------------------------------
    # Target group and health check
    # ------------------------------------------------------------------
    def _create_target_group(
        self,
        vpc: ec2.IVpc,
        prefix: str,
    ) -> elbv2.ApplicationTargetGroup:
        """Create the target group with the parameterized health check (Req 2.6)."""
        interval_seconds = self.config.health_check_interval_seconds
        # The load balancer requires a timeout strictly lower than the interval.
        timeout_seconds = min(HEALTH_CHECK_TIMEOUT_SECONDS, max(1, interval_seconds - 1))

        return elbv2.ApplicationTargetGroup(
            self,
            "TargetGroup",
            # The name is only set when it fits within the AWS limit; otherwise
            # CDK generates a unique one.
            target_group_name=(
                prefix if len(prefix) <= MAX_TARGET_GROUP_NAME_LENGTH else None
            ),
            vpc=vpc,
            port=self.container_port,
            protocol=elbv2.ApplicationProtocol.HTTP,
            # Fargate uses awsvpc networking: targets are registered by IP.
            target_type=elbv2.TargetType.IP,
            deregistration_delay=DEREGISTRATION_DELAY,
            health_check=elbv2.HealthCheck(
                enabled=True,
                path=self.health_check_path,
                protocol=elbv2.Protocol.HTTP,
                healthy_http_codes="200",
                interval=Duration.seconds(interval_seconds),
                timeout=Duration.seconds(timeout_seconds),
                healthy_threshold_count=HEALTHY_THRESHOLD_COUNT,
                # Consecutive failure threshold after which the task is
                # considered unhealthy and ECS replaces it (Reqs 2.4, 2.6).
                unhealthy_threshold_count=self.config.health_check_unhealthy_threshold,
            ),
        )
