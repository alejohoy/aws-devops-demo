"""Unit assertion tests over the reusable ``EcsWebService`` construct.

They synthesize the construct twice with the same structural parameters, varying
only the Environment configuration and the component (Frontend on port 3000,
Backend_API on 8080), just as the compute stack will do (Req 6.3), and verify
over the resulting template:

- ``desired_count`` and CPU/memory taken from the configuration (Reqs 2.5, 12.3);
- rolling update 100/200 and circuit breaker with rollback (Reqs 10.4, 10.5);
- target group health check parameterized in path, interval and consecutive
  failure threshold, the basis of automatic task replacement (Reqs 2.4, 2.6);
- dedicated log group ``/{project}/{environment}/{component}`` with
  parameterized retention and the ``awslogs`` driver (Reqs 9.1, 9.6);
- dedicated task role per component and Environment, with no broad policies
  (Req 8.1);
- secrets injected by ARN in the ``Secrets`` field and environment variables
  carrying only non-sensitive configuration (Req 8.2);
- the ``secrets`` field working as the single injection mechanism for both
  sources at once — Secrets_Manager for the Database credentials and
  Parameter_Store for the non-sensitive per-Environment values — with every
  entry landing in ``Secrets[].ValueFrom`` as an ARN reference, no value
  reaching the container definition, the execution role reading only the
  referenced parameter ARNs and the ``Environment`` field keeping exactly the
  literals the caller passed (Reqs 8.1, 8.2, 13.3).
"""

import dataclasses
import json

import pytest
from aws_cdk import App, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_ssm as ssm
from aws_cdk.assertions import Template

from app_constructs.ecs_web_service import (
    MAX_HEALTHY_PERCENT,
    MIN_HEALTHY_PERCENT,
    EcsWebService,
    resolve_log_retention,
)
from config.environments import EnvironmentConfig, get_dev_config, get_prod_config

SECRET_ENV_NAME = "DB_SECRET"

#: Components exactly as the compute stack will instantiate them (Req 6.3).
FRONTEND = ("frontend", 3000, "/")
BACKEND = ("backend-api", 8080, "/api/health")

#: Account used by the templates that need concrete ARNs in their assertions.
TEST_ACCOUNT = "111111111111"

#: Container variable -> parameter key under ``/{project}/{environment}/``, the
#: non-sensitive per-Environment values Parameter_Store delivers (Reqs 13.1, 13.3).
PARAMETER_STORE_VARIABLES: dict[str, str] = {
    "BACKEND_API_URL": "backend-api-url",
    "COGNITO_USER_POOL_ID": "cognito-user-pool-id",
    "COGNITO_CLIENT_ID": "cognito-client-id",
    "AWS_REGION": "aws-region",
}

#: Read permissions CDK's ``grant_read`` gives the execution role for each
#: referenced parameter, so the ECS agent can resolve it at task start (Req 8.2).
EXPECTED_PARAMETER_ACTIONS = {
    "ssm:DescribeParameters",
    "ssm:GetParameters",
    "ssm:GetParameter",
    "ssm:GetParameterHistory",
}


def _sentinel(variable: str) -> str:
    """Recognizable initial value that must never reach a container definition."""
    return f"sentinel-value-for-{variable.lower().replace('_', '-')}"


def _literal_variables(config: EnvironmentConfig, container_port: int) -> dict[str, str]:
    """Structural values that stay literal in ``environment`` (Reqs 13.3, 13.6)."""
    return {
        "ENVIRONMENT": config.env_name,
        "PORT": str(container_port),
        "DB_SECRET_NAME": f"{config.project}-{config.env_name}-database",
    }


def _synth(
    config: EnvironmentConfig,
    component: str,
    container_port: int,
    health_check_path: str,
    desired_count: int,
) -> Template:
    """Synthesizes the construct inside a minimal supporting stack."""
    app = App()
    stack = Stack(app, f"Test-{config.env_name}-{component}")
    vpc = ec2.Vpc(stack, "Vpc", max_azs=2)
    cluster = ecs.Cluster(stack, "Cluster", vpc=vpc)
    security_group = ec2.SecurityGroup(stack, "ServiceSg", vpc=vpc)
    secret = secretsmanager.Secret(stack, "DbSecret")

    EcsWebService(
        stack,
        "WebService",
        config=config,
        component=component,
        cluster=cluster,
        image=ecs.ContainerImage.from_registry("public.ecr.aws/docker/library/nginx"),
        container_port=container_port,
        desired_count=desired_count,
        security_group=security_group,
        vpc_subnets=ec2.SubnetSelection(
            subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
        ),
        health_check_path=health_check_path,
        environment={"AWS_REGION": config.region},
        secrets={SECRET_ENV_NAME: ecs.Secret.from_secrets_manager(secret)},
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def dev_frontend() -> Template:
    component, port, path = FRONTEND
    config = get_dev_config()
    return _synth(config, component, port, path, config.frontend_desired_count)


@pytest.fixture(scope="module")
def prod_backend() -> Template:
    component, port, path = BACKEND
    config = get_prod_config()
    return _synth(config, component, port, path, config.backend_desired_count)


def _properties(template: Template, resource_type: str) -> dict:
    """Properties of the single resource of the given type in the template."""
    resources = template.find_resources(resource_type)
    assert len(resources) == 1, f"a single {resource_type} was expected: {list(resources)}"
    return next(iter(resources.values()))["Properties"]


def _container(template: Template) -> dict:
    """Definition of the single application container of the task."""
    containers = _properties(template, "AWS::ECS::TaskDefinition")[
        "ContainerDefinitions"
    ]
    assert len(containers) == 1
    return containers[0]


# ----------------------------------------------------------------------
# Reqs 2.5, 12.3: task count and task size per Environment
# ----------------------------------------------------------------------
def test_desired_count_and_task_size_come_from_the_configuration(
    dev_frontend: Template, prod_backend: Template
) -> None:
    """The task count and CPU/memory come from the configuration (Reqs 2.5, 12.3)."""
    dev_config, prod_config = get_dev_config(), get_prod_config()

    assert (
        _properties(dev_frontend, "AWS::ECS::Service")["DesiredCount"]
        == dev_config.frontend_desired_count
    )
    assert (
        _properties(prod_backend, "AWS::ECS::Service")["DesiredCount"]
        == prod_config.backend_desired_count
    )

    dev_task = _properties(dev_frontend, "AWS::ECS::TaskDefinition")
    assert dev_task["Cpu"] == str(dev_config.task_cpu)
    assert dev_task["Memory"] == str(dev_config.task_memory)
    assert dev_task["RequiresCompatibilities"] == ["FARGATE"]


# ----------------------------------------------------------------------
# Reqs 10.4, 10.5: rolling update and circuit breaker with rollback
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_frontend", "prod_backend"])
def test_rolling_update_keeps_capacity_and_rolls_back_on_failure(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """100/200 on the rolling update and automatic rollback (Reqs 10.4, 10.5)."""
    template: Template = request.getfixturevalue(fixture_name)

    deployment = _properties(template, "AWS::ECS::Service")["DeploymentConfiguration"]

    assert deployment["MinimumHealthyPercent"] == MIN_HEALTHY_PERCENT == 100
    assert deployment["MaximumPercent"] == MAX_HEALTHY_PERCENT == 200
    assert deployment["DeploymentCircuitBreaker"] == {"Enable": True, "Rollback": True}


# ----------------------------------------------------------------------
# Reqs 2.4, 2.6: parameterized target group health check
# ----------------------------------------------------------------------
def test_health_check_uses_the_configured_path_interval_and_threshold(
    dev_frontend: Template, prod_backend: Template
) -> None:
    """Path, interval and failure threshold come from the parameters (Reqs 2.4, 2.6)."""
    for template, config, (_, port, path) in (
        (dev_frontend, get_dev_config(), FRONTEND),
        (prod_backend, get_prod_config(), BACKEND),
    ):
        target_group = _properties(
            template, "AWS::ElasticLoadBalancingV2::TargetGroup"
        )

        assert target_group["HealthCheckPath"] == path
        assert (
            target_group["HealthCheckIntervalSeconds"]
            == config.health_check_interval_seconds
        )
        assert (
            target_group["UnhealthyThresholdCount"]
            == config.health_check_unhealthy_threshold
        )
        # Fargate awsvpc networking: targets are registered by IP on the
        # container port of the component.
        assert target_group["TargetType"] == "ip"
        assert target_group["Port"] == port


def test_custom_health_check_parameters_are_reflected_in_the_template() -> None:
    """Changing the health parameters changes the target group (Req 2.6)."""
    config = dataclasses.replace(
        get_dev_config(),
        health_check_interval_seconds=15,
        health_check_unhealthy_threshold=5,
    )

    target_group = _properties(
        _synth(config, "backend-api", 8080, "/api/health", 1),
        "AWS::ElasticLoadBalancingV2::TargetGroup",
    )

    assert target_group["HealthCheckIntervalSeconds"] == 15
    assert target_group["UnhealthyThresholdCount"] == 5
    # The load balancer requires a timeout strictly lower than the interval.
    assert target_group["HealthCheckTimeoutSeconds"] < 15


# ----------------------------------------------------------------------
# Reqs 9.1, 9.6: dedicated log group with parameterized retention
# ----------------------------------------------------------------------
def test_logs_go_to_a_dedicated_log_group_per_component_and_environment(
    dev_frontend: Template, prod_backend: Template
) -> None:
    """Naming convention and retention of the component log group (Reqs 9.1, 9.6)."""
    for template, config, component in (
        (dev_frontend, get_dev_config(), FRONTEND[0]),
        (prod_backend, get_prod_config(), BACKEND[0]),
    ):
        log_group = _properties(template, "AWS::Logs::LogGroup")

        assert (
            log_group["LogGroupName"]
            == f"/{config.project}/{config.env_name}/{component}"
        )
        assert log_group["RetentionInDays"] == config.log_retention_days

        log_configuration = _container(template)["LogConfiguration"]
        assert log_configuration["LogDriver"] == "awslogs"
        assert log_configuration["Options"]["awslogs-stream-prefix"] == component


def test_log_retention_resolves_to_the_next_supported_value() -> None:
    """Arbitrary day counts are translated without losing information (Req 9.6)."""
    assert resolve_log_retention(7) is logs.RetentionDays.ONE_WEEK
    assert resolve_log_retention(30) is logs.RetentionDays.ONE_MONTH
    # 10 days is not an admitted value: the next one above is kept.
    assert resolve_log_retention(10) is logs.RetentionDays.TWO_WEEKS


# ----------------------------------------------------------------------
# Reqs 8.1, 8.2: minimal identity and secrets by ARN
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_frontend", "prod_backend"])
def test_task_role_is_dedicated_and_without_broad_managed_policies(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Task role of the component itself and without broad policies (Req 8.1)."""
    template: Template = request.getfixturevalue(fixture_name)

    roles = template.find_resources("AWS::IAM::Role")
    # One task role and one execution role, both exclusive to the component.
    assert len(roles) == 2

    for role in roles.values():
        properties = role["Properties"]
        assert properties["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] == {
            "Service": "ecs-tasks.amazonaws.com"
        }
        assert not properties.get("ManagedPolicyArns")

    role_names = {role["Properties"]["RoleName"] for role in roles.values()}
    task_definition = _properties(template, "AWS::ECS::TaskDefinition")
    assert task_definition["TaskRoleArn"] != task_definition["ExecutionRoleArn"]
    assert len(role_names) == 2


@pytest.mark.parametrize("fixture_name", ["dev_frontend", "prod_backend"])
def test_secrets_are_injected_by_reference_and_never_as_environment_values(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """The secret is injected by ARN, not by value (Req 8.2)."""
    template: Template = request.getfixturevalue(fixture_name)

    container = _container(template)

    secrets = {entry["Name"]: entry["ValueFrom"] for entry in container["Secrets"]}
    assert SECRET_ENV_NAME in secrets
    # The reference is a CloudFormation resolution to the secret ARN.
    assert isinstance(secrets[SECRET_ENV_NAME], dict)

    environment = {entry["Name"] for entry in container["Environment"]}
    assert SECRET_ENV_NAME not in environment
    assert environment == {"AWS_REGION"}


# ----------------------------------------------------------------------
# Reqs 8.1, 8.2, 13.3: `secrets` as the single injection mechanism for
# Secrets_Manager and Parameter_Store at the same time
# ----------------------------------------------------------------------
def _synth_mixed_injection(
    config: EnvironmentConfig,
    component: str,
    container_port: int,
    health_check_path: str,
) -> Template:
    """Synthesize the construct injecting both configuration sources at once.

    Reproduces what the compute stack will do: the Database credentials arrive
    from Secrets_Manager and the non-sensitive per-Environment values from
    Parameter_Store parameters under ``/{project}/{environment}/``, all through
    the same ``secrets`` mapping, while ``environment`` keeps only the
    structural literals (Reqs 8.2, 13.3).

    Each parameter is created with a sentinel value so the assertions can prove
    the value never reaches the container definition: only the ARN does.
    """
    app = App()
    stack = Stack(
        app,
        f"Mixed-{config.env_name}-{component}",
        env={"account": TEST_ACCOUNT, "region": config.region},
    )
    vpc = ec2.Vpc(stack, "Vpc", max_azs=2)
    cluster = ecs.Cluster(stack, "Cluster", vpc=vpc)
    security_group = ec2.SecurityGroup(stack, "ServiceSg", vpc=vpc)
    db_secret = secretsmanager.Secret(stack, "DbSecret")

    parameters = {
        variable: ssm.StringParameter(
            stack,
            variable.title().replace("_", ""),
            parameter_name=f"/{config.project}/{config.env_name}/{key}",
            string_value=_sentinel(variable),
        )
        for variable, key in PARAMETER_STORE_VARIABLES.items()
    }

    secrets: dict[str, ecs.Secret] = {
        SECRET_ENV_NAME: ecs.Secret.from_secrets_manager(db_secret)
    }
    secrets.update(
        {
            variable: ecs.Secret.from_ssm_parameter(parameter)
            for variable, parameter in parameters.items()
        }
    )

    EcsWebService(
        stack,
        "WebService",
        config=config,
        component=component,
        cluster=cluster,
        image=ecs.ContainerImage.from_registry("public.ecr.aws/docker/library/nginx"),
        container_port=container_port,
        desired_count=1,
        security_group=security_group,
        vpc_subnets=ec2.SubnetSelection(
            subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
        ),
        health_check_path=health_check_path,
        environment=_literal_variables(config, container_port),
        secrets=secrets,
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def mixed_dev_frontend() -> Template:
    component, port, path = FRONTEND
    return _synth_mixed_injection(get_dev_config(), component, port, path)


@pytest.fixture(scope="module")
def mixed_prod_backend() -> Template:
    component, port, path = BACKEND
    return _synth_mixed_injection(get_prod_config(), component, port, path)


MIXED_FIXTURE_NAMES = ["mixed_dev_frontend", "mixed_prod_backend"]

MIXED_FIXTURES = [
    ("mixed_dev_frontend", get_dev_config(), FRONTEND),
    ("mixed_prod_backend", get_prod_config(), BACKEND),
]


def _serialized(value: object) -> str:
    """Stable serialization of a template fragment, for structural comparison."""
    return json.dumps(value, sort_keys=True)


def _role_statements(template: Template, role_name_suffix: str) -> list[dict]:
    """Statements of every policy attached to the role with that name suffix."""
    roles = {
        logical_id: resource
        for logical_id, resource in template.find_resources("AWS::IAM::Role").items()
        if resource["Properties"]["RoleName"].endswith(role_name_suffix)
    }
    assert len(roles) == 1, f"a single '*{role_name_suffix}' role was expected: {roles}"
    role_reference = {"Ref": next(iter(roles))}

    statements: list[dict] = []
    for policy in template.find_resources("AWS::IAM::Policy").values():
        if role_reference in policy["Properties"]["Roles"]:
            statements.extend(policy["Properties"]["PolicyDocument"]["Statement"])
    return statements


@pytest.mark.parametrize(("fixture_name", "config", "component"), MIXED_FIXTURES)
def test_both_configuration_sources_are_injected_only_through_secrets_by_arn(
    fixture_name: str,
    config: EnvironmentConfig,
    component: tuple[str, int, str],
    request: pytest.FixtureRequest,
) -> None:
    """Secrets_Manager and Parameter_Store share the same ``secrets`` field (Req 13.3)."""
    template: Template = request.getfixturevalue(fixture_name)
    container = _container(template)

    secrets = {entry["Name"]: entry["ValueFrom"] for entry in container["Secrets"]}

    # Exactly one entry per injected value, from either source, and nothing else.
    assert set(secrets) == {SECRET_ENV_NAME} | set(PARAMETER_STORE_VARIABLES)

    for variable, value_from in secrets.items():
        # Every entry is a CloudFormation resolution to an ARN, never a literal.
        assert isinstance(value_from, dict), f"{variable} was injected as a literal"
        intrinsic = next(iter(value_from))
        assert intrinsic == "Ref" or intrinsic.startswith("Fn::"), (
            f"{variable} is not a reference: {value_from}"
        )

    parameter_names = {
        logical_id: resource["Properties"]["Name"]
        for logical_id, resource in template.find_resources(
            "AWS::SSM::Parameter"
        ).items()
    }
    prefix = f"/{config.project}/{config.env_name}/"

    for variable, key in PARAMETER_STORE_VARIABLES.items():
        value_from = secrets[variable]
        rendered = _serialized(value_from)
        # The reference is built as a Parameter_Store ARN, resolved by the ECS
        # agent at task start (Reqs 13.1, 13.3).
        assert ":ssm:" in rendered, variable
        assert "parameter" in rendered, variable

        # And it points at the parameter of this Environment's path, not at any
        # other one (Reqs 13.1, 13.5).
        referenced = [
            parameter_names[part["Ref"]]
            for part in value_from["Fn::Join"][1]
            if isinstance(part, dict) and part.get("Ref") in parameter_names
        ]
        assert referenced == [f"{prefix}{key}"], variable


@pytest.mark.parametrize("fixture_name", MIXED_FIXTURE_NAMES)
def test_no_injected_value_reaches_the_container_definition(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Only ARNs travel in the task definition, never the values (Reqs 8.2, 13.3)."""
    template: Template = request.getfixturevalue(fixture_name)

    task_definition = _serialized(
        _properties(template, "AWS::ECS::TaskDefinition")
    )
    execution_policy = _serialized(_role_statements(template, "-execution"))

    for variable in PARAMETER_STORE_VARIABLES:
        sentinel = _sentinel(variable)
        assert sentinel not in task_definition, (
            f"the value of {variable} leaked into the task definition"
        )
        assert sentinel not in execution_policy, (
            f"the value of {variable} leaked into the execution role policy"
        )


@pytest.mark.parametrize("fixture_name", MIXED_FIXTURE_NAMES)
def test_execution_role_reads_only_the_referenced_parameter_arns(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """The parameter grant is scoped to the referenced ARNs and nothing broader (Req 8.1)."""
    template: Template = request.getfixturevalue(fixture_name)

    secrets = {
        entry["Name"]: entry["ValueFrom"] for entry in _container(template)["Secrets"]
    }
    referenced_arns = {
        _serialized(secrets[variable]) for variable in PARAMETER_STORE_VARIABLES
    }

    parameter_statements = [
        statement
        for statement in _role_statements(template, "-execution")
        if any(action.startswith("ssm:") for action in statement["Action"])
    ]
    # One statement per referenced parameter: the grant is issued per resource.
    assert len(parameter_statements) == len(PARAMETER_STORE_VARIABLES)

    granted_arns = set()
    for statement in parameter_statements:
        assert statement["Effect"] == "Allow"
        # Read-only actions, exactly the ones the ECS agent needs to resolve the
        # reference; no write action such as ``ssm:PutParameter``.
        assert set(statement["Action"]) == EXPECTED_PARAMETER_ACTIONS

        resource = statement["Resource"]
        rendered = _serialized(resource)
        # Scoped to one concrete parameter ARN: not "*", not a path wildcard.
        assert resource != "*"
        assert "*" not in rendered, rendered
        granted_arns.add(rendered)

    # Nothing broader and nothing extra: the granted ARNs are exactly the ones
    # referenced by the container definition (Reqs 8.1, 13.5).
    assert granted_arns == referenced_arns


@pytest.mark.parametrize("fixture_name", MIXED_FIXTURE_NAMES)
def test_task_role_receives_no_parameter_permission_from_the_construct(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Resolving ``secrets`` is the execution role's job, not the task role's (Req 8.1)."""
    template: Template = request.getfixturevalue(fixture_name)

    for statement in _role_statements(template, "-task"):
        assert not any(action.startswith("ssm:") for action in statement["Action"])


@pytest.mark.parametrize(("fixture_name", "config", "component"), MIXED_FIXTURES)
def test_environment_keeps_only_the_literals_passed_by_the_caller(
    fixture_name: str,
    config: EnvironmentConfig,
    component: tuple[str, int, str],
    request: pytest.FixtureRequest,
) -> None:
    """``Environment`` holds the structural literals and nothing else (Req 13.3)."""
    template: Template = request.getfixturevalue(fixture_name)
    _, container_port, _ = component

    environment = {
        entry["Name"]: entry["Value"] for entry in _container(template)["Environment"]
    }

    assert environment == _literal_variables(config, container_port)
    # None of the externalized values reappears as a literal.
    assert not set(environment) & ({SECRET_ENV_NAME} | set(PARAMETER_STORE_VARIABLES))


def test_a_variable_declared_as_literal_and_as_reference_is_rejected() -> None:
    """A name in both ``environment`` and ``secrets`` fails at synthesis (Req 6.9)."""
    config = get_dev_config()
    app = App()
    stack = Stack(app, "Duplicate", env={"account": TEST_ACCOUNT, "region": config.region})
    vpc = ec2.Vpc(stack, "Vpc", max_azs=2)
    cluster = ecs.Cluster(stack, "Cluster", vpc=vpc)
    security_group = ec2.SecurityGroup(stack, "ServiceSg", vpc=vpc)
    parameter = ssm.StringParameter(
        stack,
        "AwsRegion",
        parameter_name=f"/{config.project}/{config.env_name}/aws-region",
        string_value=config.region,
    )

    with pytest.raises(ValueError, match="AWS_REGION"):
        EcsWebService(
            stack,
            "WebService",
            config=config,
            component="backend-api",
            cluster=cluster,
            image=ecs.ContainerImage.from_registry(
                "public.ecr.aws/docker/library/nginx"
            ),
            container_port=8080,
            desired_count=1,
            security_group=security_group,
            # The same variable as a literal and as a reference by ARN: ECS
            # would receive a container definition declaring it twice.
            environment={"AWS_REGION": config.region},
            secrets={"AWS_REGION": ecs.Secret.from_ssm_parameter(parameter)},
        )
