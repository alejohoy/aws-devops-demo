"""Unit assertion tests over the compute stack template.

They synthesize ``ComputeStack`` (together with its supporting stacks: network,
repositories, authentication and database) for the dev and prod Environments and
verify over the resulting template:

- HTTPS listener on :443 with an ACM certificate and a security policy that does
  not admit TLS earlier than 1.2 (Reqs 3.2, 8.4);
- HTTP listener on :80 that answers with a permanent 301 redirect to the HTTPS
  equivalent (Reqs 3.5, 8.5);
- ``/api/*`` routing to the Backend_API target group and default route to the
  Frontend one (Reqs 2.1, 3.1);
- ``desired_count`` and health checks taken from the Environment configuration
  (Reqs 2.5, 2.6);
- circuit breaker with automatic rollback in both services (Reqs 10.4, 10.5);
- Database credentials injected by ARN in the container definition, never as a
  value (Reqs 2.2, 8.2);
- cost defaults of the dev Environment: minimum Fargate CPU and memory, one task
  per service and Container Insights disabled (Reqs 12.1, 12.3);
- per-Environment configuration delivery through Parameter_Store: one plain
  ``String`` parameter per documented key under ``/{project}/{environment}/``
  whose value comes from the Environment declaration or from a cross-stack
  reference (Reqs 13.1, 13.2, 6.9), both containers referencing those parameters
  through ``Secrets[].ValueFrom`` while only ``ENVIRONMENT``, ``PORT`` and
  ``DB_SECRET_NAME`` stay literal (Reqs 2.3, 3.3, 13.3), the task role reading
  parameters only under its own Environment prefix (Req 13.5), no synth-time
  lookup marker in any template (Req 13.4) and no Parameter_Store client
  declared by the Sample_Application (Req 13.7).
"""

import dataclasses
import json
from pathlib import Path

import pytest
from aws_cdk import App
from aws_cdk.assertions import Template

from app_constructs.ecs_web_service import MAX_HEALTHY_PERCENT, MIN_HEALTHY_PERCENT
from app_constructs.environment_parameters import PARAMETER_KEYS
from config.environments import EnvironmentConfig, get_dev_config, get_prod_config
from config.validation import normalize_config, validate_config
from stacks.auth_stack import AuthStack
from stacks.compute_stack import (
    BACKEND_COMPONENT,
    BACKEND_PATH_PATTERN,
    BACKEND_RULE_PRIORITY,
    FRONTEND_COMPONENT,
    FRONTEND_HEALTH_CHECK_PATH,
    HTTP_TO_HTTPS_REDIRECT_STATUS,
    PARAMETER_STORE_READ_ACTIONS,
    ComputeStack,
)
from stacks.database_stack import DatabaseStack
from stacks.network_stack import (
    BACKEND_PORT,
    FRONTEND_PORT,
    HTTP_PORT,
    HTTPS_PORT,
    NetworkStack,
)
from stacks.repository_stack import RepositoryStack

LISTENER_TYPE = "AWS::ElasticLoadBalancingV2::Listener"
LISTENER_RULE_TYPE = "AWS::ElasticLoadBalancingV2::ListenerRule"
TARGET_GROUP_TYPE = "AWS::ElasticLoadBalancingV2::TargetGroup"
SERVICE_TYPE = "AWS::ECS::Service"
TASK_DEFINITION_TYPE = "AWS::ECS::TaskDefinition"
CERTIFICATE_TYPE = "AWS::CertificateManager::Certificate"
PARAMETER_TYPE = "AWS::SSM::Parameter"
IAM_ROLE_TYPE = "AWS::IAM::Role"
IAM_POLICY_TYPE = "AWS::IAM::Policy"

#: Load balancer security policies that do not negotiate TLS earlier than 1.2
#: (Reqs 3.2, 8.4). The policy name is the only evidence of the minimum TLS
#: version in the template.
TLS_12_OR_HIGHER_POLICIES = frozenset(
    {
        "ELBSecurityPolicy-TLS13-1-3-2021-06",
        "ELBSecurityPolicy-TLS13-1-2-2021-06",
        "ELBSecurityPolicy-TLS13-1-2-Res-2021-06",
        "ELBSecurityPolicy-TLS13-1-2-Ext1-2021-06",
        "ELBSecurityPolicy-TLS13-1-2-Ext2-2021-06",
        "ELBSecurityPolicy-TLS-1-2-2017-01",
        "ELBSecurityPolicy-TLS-1-2-Ext-2018-06",
        "ELBSecurityPolicy-FS-1-2-2019-08",
        "ELBSecurityPolicy-FS-1-2-Res-2019-08",
        "ELBSecurityPolicy-FS-1-2-Res-2020-10",
    }
)

#: Name fragment of the credentials injected by secret.
DB_PASSWORD_ENV = "DB_PASSWORD"

#: Database credentials injected from Secrets_Manager (Reqs 2.2, 4.4, 8.2).
DB_SECRET_VARIABLES = ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", DB_PASSWORD_ENV)

#: Per-Environment configuration the Backend_API receives from Parameter_Store
#: (Reqs 2.3, 13.3).
BACKEND_PARAMETER_VARIABLES = (
    "COGNITO_USER_POOL_ID",
    "COGNITO_CLIENT_ID",
    "AWS_REGION",
)

#: Per-Environment configuration the Frontend receives from Parameter_Store
#: (Reqs 3.3, 13.3). It adds the public entry point it calls server-side.
FRONTEND_PARAMETER_VARIABLES = ("BACKEND_API_URL", *BACKEND_PARAMETER_VARIABLES)

#: Structural values that deliberately stay literal in ``Environment``: they are
#: not Operator-tunable configuration (Reqs 13.3, 13.6).
BACKEND_LITERAL_VARIABLES = frozenset({"ENVIRONMENT", "DB_SECRET_NAME"})
FRONTEND_LITERAL_VARIABLES = frozenset({"ENVIRONMENT", "PORT"})

#: Repository root, used to inspect the Sample_Application declarations (Req 13.7).
REPOSITORY_ROOT = Path(__file__).resolve().parents[3]

#: Packages that would let the Sample_Application call Parameter_Store itself.
#: None of them may be declared: the values arrive as plain environment variables
#: resolved by the ECS agent (Req 13.7).
AWS_SDK_PACKAGES = ("boto3", "botocore", "aioboto3", "aiobotocore", "awscli")

#: Source markers of an AWS SDK client in either component of the
#: Sample_Application (Req 13.7).
AWS_SDK_SOURCE_MARKERS = ("boto3", "botocore", "@aws-sdk/", "aws-sdk")

#: Marker CloudFormation leaves behind when a value is read from Parameter_Store
#: at synthesis or deployment time instead of being referenced by ARN (Req 13.4).
SYNTH_TIME_LOOKUP_MARKER = "{{resolve:ssm:"


# ----------------------------------------------------------------------
# Synthesis and template reading helpers
# ----------------------------------------------------------------------
def _with_domain(config: EnvironmentConfig) -> EnvironmentConfig:
    """Adds a domain and hosted zone to the Environment to enable HTTPS (Req 3.2)."""
    return dataclasses.replace(
        config,
        domain_name=f"{config.env_name}.example.com",
        hosted_zone_id="Z0123456789ABCDEFGHIJ",
    )


def _synth(config: EnvironmentConfig) -> Template:
    """Synthesizes the compute stack of the Environment with its supporting stacks."""
    config = normalize_config(config)
    validate_config(config)
    app = App()
    suffix = config.env_name
    network = NetworkStack(app, f"Network-{suffix}", config=config)
    repositories = RepositoryStack(app, f"Repository-{suffix}", config=config)
    auth = AuthStack(app, f"Auth-{suffix}", config=config)
    database = DatabaseStack(app, f"Database-{suffix}", config=config, network=network)
    compute = ComputeStack(
        app,
        f"Compute-{suffix}",
        config=config,
        network=network,
        repositories=repositories,
        auth=auth,
        database=database,
    )
    return Template.from_stack(compute)


@pytest.fixture(scope="module")
def dev_template() -> Template:
    return _synth(_with_domain(get_dev_config()))


@pytest.fixture(scope="module")
def prod_template() -> Template:
    return _synth(_with_domain(get_prod_config()))


@pytest.fixture(scope="module")
def dev_without_domain_template() -> Template:
    return _synth(get_dev_config())


def _listener(template: Template, port: int) -> dict:
    """Properties of the single load balancer listener on the given port."""
    listeners = [
        resource["Properties"]
        for resource in template.find_resources(LISTENER_TYPE).values()
        if resource["Properties"]["Port"] == port
    ]
    assert len(listeners) == 1, f"a single listener was expected on port {port}"
    return listeners[0]


def _target_group_id(template: Template, config: EnvironmentConfig, component: str) -> str:
    """Logical id of the target group of the given component."""
    name = f"{config.project}-{config.env_name}-{component}"
    matches = [
        logical_id
        for logical_id, resource in template.find_resources(TARGET_GROUP_TYPE).items()
        if resource["Properties"].get("Name") == name
    ]
    assert len(matches) == 1, f"a single target group '{name}' was expected"
    return matches[0]


def _target_group(template: Template, config: EnvironmentConfig, component: str) -> dict:
    logical_id = _target_group_id(template, config, component)
    return template.find_resources(TARGET_GROUP_TYPE)[logical_id]["Properties"]


def _by_name(template: Template, resource_type: str, name_key: str, name: str) -> dict:
    """Properties of the single resource of the given type with that name."""
    matches = [
        resource["Properties"]
        for resource in template.find_resources(resource_type).values()
        if resource["Properties"].get(name_key) == name
    ]
    assert len(matches) == 1, f"a single {resource_type} '{name}' was expected"
    return matches[0]


def _service(template: Template, config: EnvironmentConfig, component: str) -> dict:
    prefix = f"{config.project}-{config.env_name}-{component}"
    return _by_name(template, SERVICE_TYPE, "ServiceName", prefix)


def _container(template: Template, config: EnvironmentConfig, component: str) -> dict:
    prefix = f"{config.project}-{config.env_name}-{component}"
    task = _by_name(template, TASK_DEFINITION_TYPE, "Family", prefix)
    containers = task["ContainerDefinitions"]
    assert len(containers) == 1
    return containers[0]


def _forwarded_target_group_ids(actions: list[dict]) -> set[str]:
    """Logical ids of the target groups traffic is forwarded to."""
    return {
        action["TargetGroupArn"]["Ref"]
        for action in actions
        if action["Type"] == "forward"
    }


def _serialized(value: object) -> str:
    """Stable serialization of a template fragment, for structural comparison."""
    return json.dumps(value, sort_keys=True)


def _container_secrets(container: dict) -> dict[str, object]:
    """References injected through ``Secrets``, keyed by variable name."""
    return {entry["Name"]: entry["ValueFrom"] for entry in container.get("Secrets", [])}


def _container_environment(container: dict) -> dict[str, object]:
    """Literal values injected through ``Environment``, keyed by variable name."""
    return {
        entry["Name"]: entry["Value"] for entry in container.get("Environment", [])
    }


def _parameters_by_name(template: Template) -> dict[str, dict]:
    """Properties of every Parameter_Store parameter, keyed by full path."""
    return {
        resource["Properties"]["Name"]: resource["Properties"]
        for resource in template.find_resources(PARAMETER_TYPE).values()
    }


def _parameter_names_by_logical_id(template: Template) -> dict[str, str]:
    """Full path of every Parameter_Store parameter, keyed by logical id."""
    return {
        logical_id: resource["Properties"]["Name"]
        for logical_id, resource in template.find_resources(PARAMETER_TYPE).items()
    }


def _referenced_parameter(value_from: object, names_by_logical_id: dict[str, str]) -> str | None:
    """Path of the parameter a ``Secrets[].ValueFrom`` entry points at.

    ``ecs.Secret.from_ssm_parameter`` renders the parameter ARN as an
    ``Fn::Join`` that includes a ``Ref`` to the parameter resource; returns
    ``None`` when the reference comes from another source (a Secrets_Manager
    secret, for instance).
    """
    if not isinstance(value_from, dict):
        return None

    parts = value_from.get("Fn::Join", ["", []])[1]
    referenced = [
        names_by_logical_id[part["Ref"]]
        for part in parts
        if isinstance(part, dict) and part.get("Ref") in names_by_logical_id
    ]
    if not referenced:
        return None
    assert len(referenced) == 1, f"a single parameter was expected: {referenced}"
    return referenced[0]


def _expected_parameter_names(config: EnvironmentConfig) -> set[str]:
    """Expected full path of the documented keys of the Environment (Req 13.1)."""
    prefix = f"/{config.project}/{config.env_name}/"
    return {f"{prefix}{key}" for key in PARAMETER_KEYS.values()}


def _parameter_name(config: EnvironmentConfig, variable: str) -> str:
    """Path of the parameter injected as ``variable`` in the Environment."""
    return f"/{config.project}/{config.env_name}/{PARAMETER_KEYS[variable]}"


def _role_statements(template: Template, role_name: str) -> list[dict]:
    """Statements of every policy attached to the role with that exact name."""
    roles = {
        logical_id: resource
        for logical_id, resource in template.find_resources(IAM_ROLE_TYPE).items()
        if resource["Properties"].get("RoleName") == role_name
    }
    assert len(roles) == 1, f"a single role '{role_name}' was expected"
    role_reference = {"Ref": next(iter(roles))}

    statements: list[dict] = []
    for policy in template.find_resources(IAM_POLICY_TYPE).values():
        if role_reference in policy["Properties"]["Roles"]:
            statements.extend(policy["Properties"]["PolicyDocument"]["Statement"])
    return statements


def _actions(statement: dict) -> set[str]:
    """Actions of a policy statement, in either the string or the list form."""
    action = statement["Action"]
    return {action} if isinstance(action, str) else set(action)


# ----------------------------------------------------------------------
# Reqs 3.2, 8.4: HTTPS listener with TLS 1.2 or higher
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_https_listener_uses_a_certificate_and_tls_12_or_higher(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """The public entry point encrypts with TLS >= 1.2 (Reqs 3.2, 8.4)."""
    template: Template = request.getfixturevalue(fixture_name)

    listener = _listener(template, HTTPS_PORT)

    assert listener["Protocol"] == "HTTPS"
    assert listener["SslPolicy"] in TLS_12_OR_HIGHER_POLICIES
    # The certificate is an ACM resource of the Environment itself, for its domain.
    assert len(listener["Certificates"]) == 1
    template.resource_count_is(CERTIFICATE_TYPE, 1)


@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_certificate_covers_the_environment_domain(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """The certificate is valid for the Environment domain (Req 3.2)."""
    template: Template = request.getfixturevalue(fixture_name)
    env_name = "dev" if fixture_name == "dev_template" else "prod"

    certificate = next(
        iter(template.find_resources(CERTIFICATE_TYPE).values())
    )["Properties"]

    assert certificate["DomainName"] == f"{env_name}.example.com"
    # DNS validation: it requires no manual email intervention.
    assert certificate["ValidationMethod"] == "DNS"


# ----------------------------------------------------------------------
# Reqs 3.5, 8.5: HTTP -> HTTPS redirect
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_http_listener_redirects_permanently_to_https(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Unencrypted traffic is redirected with a 301 to HTTPS (Reqs 3.5, 8.5)."""
    template: Template = request.getfixturevalue(fixture_name)

    listener = _listener(template, HTTP_PORT)

    assert listener["Protocol"] == "HTTP"
    assert len(listener["DefaultActions"]) == 1
    action = listener["DefaultActions"][0]

    assert action["Type"] == "redirect"
    assert action["RedirectConfig"]["Protocol"] == "HTTPS"
    assert action["RedirectConfig"]["Port"] == str(HTTPS_PORT)
    assert action["RedirectConfig"]["StatusCode"] == HTTP_TO_HTTPS_REDIRECT_STATUS
    assert HTTP_TO_HTTPS_REDIRECT_STATUS == "HTTP_301"
    # Port 80 does not serve the application: it only redirects.
    assert not _forwarded_target_group_ids(listener["DefaultActions"])


def test_without_domain_the_environment_has_no_tls_and_serves_over_http(
    dev_without_domain_template: Template,
) -> None:
    """Without a domain there is no certificate nor HTTPS listener (Reqs 3.2, 8.4)."""
    template = dev_without_domain_template
    config = get_dev_config()

    template.resource_count_is(CERTIFICATE_TYPE, 0)
    template.resource_count_is(LISTENER_TYPE, 1)

    # The single listener serves the application over HTTP so that the
    # Environment remains deployable; the absence of TLS is warned during
    # synthesis.
    listener = _listener(template, HTTP_PORT)
    assert _forwarded_target_group_ids(listener["DefaultActions"]) == {
        _target_group_id(template, config, FRONTEND_COMPONENT)
    }


# ----------------------------------------------------------------------
# Reqs 2.1, 3.1: /api/* routing to the Backend_API, default to the Frontend
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_api_path_routes_to_the_backend_and_the_rest_to_the_frontend(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """``/api/*`` goes to the Backend_API and the rest to the Frontend (Reqs 2.1, 3.1)."""
    template: Template = request.getfixturevalue(fixture_name)
    config = get_dev_config() if fixture_name == "dev_template" else get_prod_config()

    # Default route of the HTTPS listener: the Frontend with SSR.
    https_listener = _listener(template, HTTPS_PORT)
    assert _forwarded_target_group_ids(https_listener["DefaultActions"]) == {
        _target_group_id(template, config, FRONTEND_COMPONENT)
    }

    rules = template.find_resources(LISTENER_RULE_TYPE)
    assert len(rules) == 1, "a single routing rule was expected"
    rule = next(iter(rules.values()))["Properties"]

    assert rule["Priority"] == BACKEND_RULE_PRIORITY
    assert rule["Conditions"] == [
        {"Field": "path-pattern", "PathPatternConfig": {"Values": [BACKEND_PATH_PATTERN]}}
    ]
    assert BACKEND_PATH_PATTERN == "/api/*"
    assert _forwarded_target_group_ids(rule["Actions"]) == {
        _target_group_id(template, config, BACKEND_COMPONENT)
    }


@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_each_component_is_served_on_its_own_container_port(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Frontend on 3000 and Backend_API on 8080 (Reqs 2.1, 3.1)."""
    template: Template = request.getfixturevalue(fixture_name)
    config = get_dev_config() if fixture_name == "dev_template" else get_prod_config()

    assert _target_group(template, config, FRONTEND_COMPONENT)["Port"] == FRONTEND_PORT
    assert _target_group(template, config, BACKEND_COMPONENT)["Port"] == BACKEND_PORT


# ----------------------------------------------------------------------
# Reqs 2.5, 2.6: parameterized task count and health checks
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_desired_count_of_each_service_comes_from_the_configuration(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """The number of tasks per component is an IaC parameter (Req 2.5)."""
    template: Template = request.getfixturevalue(fixture_name)
    config = get_dev_config() if fixture_name == "dev_template" else get_prod_config()

    backend = _service(template, config, BACKEND_COMPONENT)
    frontend = _service(template, config, FRONTEND_COMPONENT)

    assert backend["DesiredCount"] == config.backend_desired_count
    assert frontend["DesiredCount"] == config.frontend_desired_count
    assert backend["DesiredCount"] >= 1
    assert frontend["DesiredCount"] >= 1


@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_health_checks_use_the_configured_path_interval_and_threshold(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Path, interval and failure threshold come from the configuration (Req 2.6)."""
    template: Template = request.getfixturevalue(fixture_name)
    config = get_dev_config() if fixture_name == "dev_template" else get_prod_config()

    backend = _target_group(template, config, BACKEND_COMPONENT)
    frontend = _target_group(template, config, FRONTEND_COMPONENT)

    assert backend["HealthCheckPath"] == config.health_check_path
    # The SSR of the main page is the health check of the Frontend (Req 3.6).
    assert frontend["HealthCheckPath"] == FRONTEND_HEALTH_CHECK_PATH

    for target_group in (backend, frontend):
        assert (
            target_group["HealthCheckIntervalSeconds"]
            == config.health_check_interval_seconds
        )
        assert (
            target_group["UnhealthyThresholdCount"]
            == config.health_check_unhealthy_threshold
        )


def test_custom_counts_and_health_check_parameters_reach_the_template() -> None:
    """Changing the Environment parameters changes the template (Reqs 2.5, 2.6)."""
    config = normalize_config(
        dataclasses.replace(
            _with_domain(get_dev_config()),
            backend_desired_count=3,
            frontend_desired_count=2,
            health_check_path="/api/status",
            health_check_interval_seconds=15,
            health_check_unhealthy_threshold=5,
        )
    )

    template = _synth(config)

    assert _service(template, config, BACKEND_COMPONENT)["DesiredCount"] == 3
    assert _service(template, config, FRONTEND_COMPONENT)["DesiredCount"] == 2

    backend = _target_group(template, config, BACKEND_COMPONENT)
    assert backend["HealthCheckPath"] == "/api/status"
    assert backend["HealthCheckIntervalSeconds"] == 15
    assert backend["UnhealthyThresholdCount"] == 5


# ----------------------------------------------------------------------
# Reqs 10.4, 10.5: deployment without service loss and with rollback
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_both_services_roll_out_without_downtime_and_roll_back_on_failure(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Rolling update 100/200 and automatic rollback (Reqs 10.4, 10.5)."""
    template: Template = request.getfixturevalue(fixture_name)
    config = get_dev_config() if fixture_name == "dev_template" else get_prod_config()

    for component in (BACKEND_COMPONENT, FRONTEND_COMPONENT):
        deployment = _service(template, config, component)["DeploymentConfiguration"]

        assert deployment["MinimumHealthyPercent"] == MIN_HEALTHY_PERCENT == 100
        assert deployment["MaximumPercent"] == MAX_HEALTHY_PERCENT == 200
        assert deployment["DeploymentCircuitBreaker"] == {
            "Enable": True,
            "Rollback": True,
        }


# ----------------------------------------------------------------------
# Reqs 2.2, 8.2: Database credentials by ARN
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_database_credentials_are_injected_by_secret_reference(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Credentials arrive by secret ARN, never by value (Reqs 2.2, 8.2)."""
    template: Template = request.getfixturevalue(fixture_name)
    config = get_dev_config() if fixture_name == "dev_template" else get_prod_config()

    container = _container(template, config, BACKEND_COMPONENT)

    secrets = _container_secrets(container)
    assert set(DB_SECRET_VARIABLES) <= set(secrets)
    # Each value is a CloudFormation resolution to the secret ARN, not a literal
    # string with the credential.
    for value_from in secrets.values():
        assert isinstance(value_from, dict)

    environment = _container_environment(container)
    # No credential travels as a container environment variable.
    assert not set(DB_SECRET_VARIABLES) & set(environment)
    # The only literals left are the structural ones; the identifiers of the
    # Authentication_Service now arrive by parameter ARN through ``Secrets``
    # (Reqs 2.3, 13.3).
    assert environment["ENVIRONMENT"] == config.env_name
    assert set(BACKEND_PARAMETER_VARIABLES) <= set(secrets)
    assert not set(BACKEND_PARAMETER_VARIABLES) & set(environment)


def test_frontend_container_has_no_database_secrets(dev_template: Template) -> None:
    """The Frontend receives no Database credentials (Req 8.2).

    Its ``Secrets`` field is not empty any more: it carries the Environment's
    Parameter_Store references (Req 13.3). What must be absent is any entry
    coming from Secrets_Manager, so the Frontend can neither read nor leak the
    Database credentials.
    """
    config = get_dev_config()
    container = _container(dev_template, config, FRONTEND_COMPONENT)

    secrets = _container_secrets(container)
    # Every entry resolves to a Parameter_Store parameter of this Environment,
    # which leaves no room for a Secrets_Manager reference.
    names_by_logical_id = _parameter_names_by_logical_id(dev_template)
    for variable, value_from in secrets.items():
        assert _referenced_parameter(value_from, names_by_logical_id) is not None, (
            f"{variable} does not come from this Environment's Parameter_Store"
        )
    assert set(secrets) == set(FRONTEND_PARAMETER_VARIABLES)
    assert not set(DB_SECRET_VARIABLES) & set(secrets)

    environment = _container_environment(container)
    assert not set(DB_SECRET_VARIABLES) & set(environment)
    assert "DB_SECRET_NAME" not in environment


# ----------------------------------------------------------------------
# Reqs 12.1, 12.3: cost defaults of the development Environment
# ----------------------------------------------------------------------
def test_dev_defaults_use_the_smallest_fargate_task_size(
    dev_without_domain_template: Template,
) -> None:
    """dev uses minimum Fargate CPU and memory and one task (Reqs 12.1, 12.3)."""
    template = dev_without_domain_template
    config = get_dev_config()

    for component in (BACKEND_COMPONENT, FRONTEND_COMPONENT):
        prefix = f"{config.project}-{config.env_name}-{component}"
        task = _by_name(template, TASK_DEFINITION_TYPE, "Family", prefix)

        # 256 CPU units / 512 MiB is the smallest Fargate combination.
        assert task["Cpu"] == "256" == str(config.task_cpu)
        assert task["Memory"] == "512" == str(config.task_memory)
        assert task["RequiresCompatibilities"] == ["FARGATE"]

        assert _service(template, config, component)["DesiredCount"] == 1


def test_dev_cluster_does_not_enable_billable_container_insights(
    dev_without_domain_template: Template,
) -> None:
    """Container Insights stays disabled for cost reasons (Reqs 9.2, 12.3)."""
    clusters = dev_without_domain_template.find_resources("AWS::ECS::Cluster")
    assert len(clusters) == 1
    settings = next(iter(clusters.values()))["Properties"]["ClusterSettings"]

    insights = {setting["Name"]: setting["Value"] for setting in settings}
    assert insights["containerInsights"] == "disabled"


def test_production_scales_out_without_changing_the_code(
    prod_template: Template,
) -> None:
    """prod raises the task count through configuration only (Reqs 2.5, 12.2)."""
    prod_config = get_prod_config()

    assert prod_config.backend_desired_count > get_dev_config().backend_desired_count
    assert (
        _service(prod_template, prod_config, BACKEND_COMPONENT)["DesiredCount"]
        == prod_config.backend_desired_count
    )

# ----------------------------------------------------------------------
# Reqs 13.1, 13.2: one plain String parameter per documented key, under the
# Environment's path prefix
# ----------------------------------------------------------------------
#: Templates of the Environments with HTTPS enabled, with the configuration the
#: compute stack was synthesized from.
PARAMETER_FIXTURES = [
    ("dev_template", _with_domain(get_dev_config())),
    ("prod_template", _with_domain(get_prod_config())),
]

PARAMETER_FIXTURE_NAMES = [
    "dev_template",
    "prod_template",
    "dev_without_domain_template",
]


@pytest.mark.parametrize(("fixture_name", "config"), PARAMETER_FIXTURES)
def test_compute_stack_creates_the_environment_parameters_as_plain_strings(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """Exactly the 4 documented keys, of type ``String`` (Reqs 13.1, 13.2)."""
    template: Template = request.getfixturevalue(fixture_name)

    template.resource_count_is(PARAMETER_TYPE, len(PARAMETER_KEYS))
    parameters = _parameters_by_name(template)

    assert set(parameters) == _expected_parameter_names(config)
    for name, properties in parameters.items():
        assert properties["Type"] == "String", name

    # Not even as a string inside another resource: every secret stays in
    # Secrets_Manager (Reqs 4.4, 13.2).
    assert "SecureString" not in _serialized(template.to_json())


# ----------------------------------------------------------------------
# Req 6.9: the value of each parameter comes from the configuration
# declaration or from a cross-stack reference of the same Environment
# ----------------------------------------------------------------------
@pytest.mark.parametrize(("fixture_name", "config"), PARAMETER_FIXTURES)
def test_parameter_values_come_from_the_configuration_or_a_cross_stack_reference(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """``EnvironmentConfig`` remains the source of truth for the values (Req 6.9)."""
    template: Template = request.getfixturevalue(fixture_name)
    parameters = _parameters_by_name(template)

    # Declared directly in the Environment configuration.
    region = parameters[_parameter_name(config, "AWS_REGION")]
    assert region["Value"] == config.region

    # Derived from ``domain_name``: with a certificate the public entry point is
    # the Environment's domain over HTTPS.
    backend_api_url = parameters[_parameter_name(config, "BACKEND_API_URL")]
    assert backend_api_url["Value"] == f"https://{config.domain_name}"

    # Resolved from the Authentication_Service of the same Environment, so they
    # stay CloudFormation references instead of values baked in at synthesis
    # time (Req 13.4).
    for variable in ("COGNITO_USER_POOL_ID", "COGNITO_CLIENT_ID"):
        value = parameters[_parameter_name(config, variable)]["Value"]
        assert isinstance(value, dict), f"{variable} resolved to a literal: {value}"
        intrinsic = next(iter(value))
        assert intrinsic == "Ref" or intrinsic.startswith("Fn::"), (
            f"{variable} is not a CloudFormation reference: {value}"
        )


def test_backend_api_url_falls_back_to_the_load_balancer_dns_name(
    dev_without_domain_template: Template,
) -> None:
    """With no domain the public entry point is the load balancer (Req 13.1)."""
    config = get_dev_config()

    parameters = _parameters_by_name(dev_without_domain_template)
    assert set(parameters) == _expected_parameter_names(config)

    value = parameters[_parameter_name(config, "BACKEND_API_URL")]["Value"]
    assert isinstance(value, dict)
    assert "DNSName" in _serialized(value)


# ----------------------------------------------------------------------
# Reqs 2.3, 3.3, 13.3: both containers reference the parameters by ARN
# ----------------------------------------------------------------------
@pytest.mark.parametrize(("fixture_name", "config"), PARAMETER_FIXTURES)
def test_both_containers_reference_the_parameters_through_secrets_by_arn(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """Each container gets its configuration by parameter ARN (Reqs 2.3, 3.3, 13.3)."""
    template: Template = request.getfixturevalue(fixture_name)
    names_by_logical_id = _parameter_names_by_logical_id(template)

    for component, variables in (
        (BACKEND_COMPONENT, BACKEND_PARAMETER_VARIABLES),
        (FRONTEND_COMPONENT, FRONTEND_PARAMETER_VARIABLES),
    ):
        secrets = _container_secrets(_container(template, config, component))
        assert set(variables) <= set(secrets), component

        for variable in variables:
            value_from = secrets[variable]
            rendered = _serialized(value_from)
            # A Parameter_Store ARN the ECS agent resolves at task start, never
            # the value itself (Reqs 8.2, 13.3).
            assert ":ssm:" in rendered, f"{component}/{variable}: {rendered}"
            assert ":parameter" in rendered, f"{component}/{variable}: {rendered}"
            # And it points at the parameter of this Environment's path.
            assert _referenced_parameter(value_from, names_by_logical_id) == (
                _parameter_name(config, variable)
            ), f"{component}/{variable}"


@pytest.mark.parametrize(("fixture_name", "config"), PARAMETER_FIXTURES)
def test_only_the_structural_values_remain_literal_in_the_environment_field(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """The migrated keys left ``Environment`` for good (Reqs 13.3, 13.6)."""
    template: Template = request.getfixturevalue(fixture_name)

    backend = _container_environment(_container(template, config, BACKEND_COMPONENT))
    frontend = _container_environment(_container(template, config, FRONTEND_COMPONENT))

    assert set(backend) == BACKEND_LITERAL_VARIABLES
    assert set(frontend) == FRONTEND_LITERAL_VARIABLES

    # ``ENVIRONMENT`` is the Environment's own identity and part of the parameter
    # path, so resolving it from that path would be circular.
    assert backend["ENVIRONMENT"] == config.env_name
    assert frontend["ENVIRONMENT"] == config.env_name
    # ``PORT`` is structural: it must match the port mapping and the target group.
    assert frontend["PORT"] == str(FRONTEND_PORT)
    # ``DB_SECRET_NAME`` is a pointer to the Secrets_Manager resource of the same
    # deployment, used by the fail-fast startup (Req 8.3), never the value.
    assert "DB_SECRET_NAME" in backend
    assert DB_PASSWORD_ENV not in _serialized(backend["DB_SECRET_NAME"])

    # No key delivered by Parameter_Store is duplicated as a literal.
    for variable in PARAMETER_KEYS:
        assert variable not in backend, variable
        assert variable not in frontend, variable


# ----------------------------------------------------------------------
# Reqs 8.1, 13.5: the task role reads only its own Environment's prefix
# ----------------------------------------------------------------------
@pytest.mark.parametrize(("fixture_name", "config"), PARAMETER_FIXTURES)
def test_task_roles_read_parameters_only_under_the_environment_prefix(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """No task role can reach another Environment's path (Reqs 8.1, 13.5)."""
    template: Template = request.getfixturevalue(fixture_name)
    other_env_name = "prod" if config.env_name == "dev" else "dev"

    for component in (BACKEND_COMPONENT, FRONTEND_COMPONENT):
        role_name = f"{config.project}-{config.env_name}-{component}-task"
        statements = _role_statements(template, role_name)

        parameter_statements = [
            statement
            for statement in statements
            if any(action.startswith("ssm:") for action in _actions(statement))
        ]
        # A single statement, and it is the only permission the role holds: the
        # task role starts empty and receives nothing else (Req 8.1).
        assert len(parameter_statements) == 1, role_name
        assert len(statements) == 1, role_name

        statement = parameter_statements[0]
        assert statement["Effect"] == "Allow"
        # Read-only actions: no ``ssm:PutParameter`` and no wildcard action.
        assert _actions(statement) == set(PARAMETER_STORE_READ_ACTIONS)

        resource = statement["Resource"]
        rendered = _serialized(resource)
        assert resource != "*", role_name
        # Scoped to this Environment's prefix, and to nothing beyond it.
        assert f"parameter/{config.project}/{config.env_name}/*" in rendered, rendered
        assert f"/{config.project}/{other_env_name}/" not in rendered, rendered


def test_dev_and_prod_templates_share_no_parameter_prefix(
    dev_template: Template, prod_template: Template
) -> None:
    """The path prefix is the isolation unit between Environments (Req 13.5)."""
    dev_config, prod_config = get_dev_config(), get_prod_config()
    dev_prefix = f"/{dev_config.project}/{dev_config.env_name}/"
    prod_prefix = f"/{prod_config.project}/{prod_config.env_name}/"

    dev_names = set(_parameters_by_name(dev_template))
    prod_names = set(_parameters_by_name(prod_template))

    assert dev_prefix != prod_prefix
    assert not dev_names & prod_names
    assert all(name.startswith(dev_prefix) for name in dev_names)
    assert all(name.startswith(prod_prefix) for name in prod_names)
    # Neither prefix contains the other, so a wildcard on one Environment never
    # matches a parameter of the other one.
    assert not dev_prefix.startswith(prod_prefix)
    assert not prod_prefix.startswith(dev_prefix)

    # And neither template names the other Environment's path anywhere, not even
    # inside an IAM resource pattern.
    assert prod_prefix not in _serialized(dev_template.to_json())
    assert dev_prefix not in _serialized(prod_template.to_json())


# ----------------------------------------------------------------------
# Req 13.4: no value read from Parameter_Store at synthesis time
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", PARAMETER_FIXTURE_NAMES)
def test_template_contains_no_synth_time_parameter_lookup(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Parameters are created and referenced, never read at synth time (Req 13.4)."""
    template: Template = request.getfixturevalue(fixture_name)

    assert SYNTH_TIME_LOOKUP_MARKER not in _serialized(template.to_json())


# ----------------------------------------------------------------------
# Req 13.7: the Sample_Application cannot call Parameter_Store
# ----------------------------------------------------------------------
def test_sample_application_declares_no_parameter_store_client() -> None:
    """Configuration arrives as plain environment variables (Req 13.7).

    Parameter_Store is a delivery mechanism resolved by the ECS agent: neither
    component declares an AWS SDK, so neither one is able to call
    Parameter_Store at runtime even if it wanted to.
    """
    requirements = (REPOSITORY_ROOT / "app" / "backend" / "requirements.txt").read_text(
        encoding="utf-8"
    )
    declared = [
        line.strip().lower()
        for line in requirements.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert declared, "the Backend_API declares no runtime dependency"
    for package in AWS_SDK_PACKAGES:
        assert not any(line.startswith(package) for line in declared), (
            f"the Backend_API declares '{package}': it could call Parameter_Store"
        )

    frontend_manifest = json.loads(
        (REPOSITORY_ROOT / "app" / "frontend" / "package.json").read_text(
            encoding="utf-8"
        )
    )
    frontend_dependencies = {
        *frontend_manifest.get("dependencies", {}),
        *frontend_manifest.get("devDependencies", {}),
    }
    for dependency in frontend_dependencies:
        assert "aws-sdk" not in dependency.lower(), (
            f"the Frontend declares '{dependency}': it could call Parameter_Store"
        )

    # And no source file of either component imports an AWS SDK to resolve its
    # configuration: both read ordinary environment variables.
    sources = [
        *(REPOSITORY_ROOT / "app" / "backend" / "src").rglob("*.py"),
        *(REPOSITORY_ROOT / "app" / "frontend" / "src").rglob("*.ts"),
        *(REPOSITORY_ROOT / "app" / "frontend" / "src").rglob("*.tsx"),
    ]
    assert sources, "no Sample_Application source file was found"
    for source in sources:
        content = source.read_text(encoding="utf-8").lower()
        for marker in AWS_SDK_SOURCE_MARKERS:
            assert marker not in content, f"{source} uses '{marker}'"
