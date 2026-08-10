"""Unit assertion tests over the reusable ``EnvironmentParameters`` construct.

They synthesize the construct twice inside a minimal supporting stack, varying
only the Environment configuration, and verify over the resulting template:

- exactly one ``AWS::SSM::Parameter`` per documented key, with the expected name
  under ``/{project}/{environment}/``;
- every parameter of type ``String`` in the standard tier, with no
  ``SecureString`` anywhere in the template, because the construct publishes
  non-sensitive configuration only;
- the value of ``region`` taken from ``EnvironmentConfig``, which stays the
  single source of truth in code for the initial values;
- no key using a prefix Parameter_Store reserves, a constraint that only
  surfaces at deployment time and therefore cannot be caught by synthesis;
- the values that come from other constructs of the Environment (public URL and
  Authentication_Service identifiers) resolving to CloudFormation references
  instead of literals, and no ``{{resolve:ssm:`` marker in the template, so
  synthesis reads no Parameter_Store value and needs no AWS credentials;
- the dev and prod parameter names sharing no prefix, and the ARN pattern used
  to scope the task role statement matching one Environment's path only.
"""

import json

import pytest
from aws_cdk import App, Stack
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk.assertions import Template

from app_constructs.environment_parameters import (
    PARAMETER_KEYS,
    PARAMETER_NAMESPACE,
    RESERVED_PARAMETER_PREFIXES,
    EnvironmentParameters,
    environment_path_prefix,
    validate_parameter_name,
)
from config.environments import EnvironmentConfig, get_dev_config, get_prod_config

PARAMETER_TYPE = "AWS::SSM::Parameter"

#: Variables whose value the construct cannot derive: they come from other
#: constructs of the same Environment and must stay references.
CROSS_STACK_VARIABLES = (
    "BACKEND_API_URL",
    "COGNITO_USER_POOL_ID",
    "COGNITO_CLIENT_ID",
)


def _synth(config: EnvironmentConfig) -> Template:
    """Synthesize the construct with cross-stack inputs, as the caller will.

    The public URL and the Authentication_Service identifiers are taken from real
    constructs so their values are CloudFormation tokens, exactly as the compute
    stack passes them.
    """
    app = App()
    stack = Stack(app, f"Test-{config.env_name}-parameters")

    vpc = ec2.Vpc(stack, "Vpc", max_azs=2)
    load_balancer = elbv2.ApplicationLoadBalancer(
        stack, "LoadBalancer", vpc=vpc, internet_facing=True
    )
    user_pool = cognito.UserPool(stack, "UserPool")
    user_pool_client = user_pool.add_client("Client")

    EnvironmentParameters(
        stack,
        "EnvironmentParameters",
        config=config,
        backend_api_url=f"http://{load_balancer.load_balancer_dns_name}",
        cognito_user_pool_id=user_pool.user_pool_id,
        cognito_client_id=user_pool_client.user_pool_client_id,
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def dev_template() -> Template:
    return _synth(get_dev_config())


@pytest.fixture(scope="module")
def prod_template() -> Template:
    return _synth(get_prod_config())


def _parameters_by_name(template: Template) -> dict[str, dict]:
    """Properties of every Parameter_Store parameter, keyed by full path."""
    return {
        resource["Properties"]["Name"]: resource["Properties"]
        for resource in template.find_resources(PARAMETER_TYPE).values()
    }


def _expected_names(config: EnvironmentConfig) -> set[str]:
    """Expected full path of the 4 documented keys."""
    prefix = environment_path_prefix(config.project, config.env_name)
    return {f"{prefix}{key}" for key in PARAMETER_KEYS.values()}


# ----------------------------------------------------------------------
# Rone parameter per documented key, under the Environment's path
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("fixture_name", "config"),
    [("dev_template", get_dev_config()), ("prod_template", get_prod_config())],
)
def test_creates_one_parameter_per_documented_key_under_the_environment_path(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """Exactly the 4 documented parameters, named by convention."""
    template: Template = request.getfixturevalue(fixture_name)

    template.resource_count_is(PARAMETER_TYPE, len(PARAMETER_KEYS))
    assert len(PARAMETER_KEYS) == 4

    assert set(_parameters_by_name(template)) == _expected_names(config)


# ----------------------------------------------------------------------
# plain String parameters, never SecureString
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_every_parameter_is_a_plain_string_in_the_standard_tier(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Non-sensitive configuration only: no ``SecureString``."""
    template: Template = request.getfixturevalue(fixture_name)

    for name, properties in _parameters_by_name(template).items():
        assert properties["Type"] == "String", name
        assert properties["Tier"] == "Standard", name

    # Not even as a string inside another resource: the Database credentials stay
    # in Secrets_Manager.
    assert "SecureString" not in json.dumps(template.to_json())


# ----------------------------------------------------------------------
# the configuration declaration is the source of truth
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("fixture_name", "config"),
    [("dev_template", get_dev_config()), ("prod_template", get_prod_config())],
)
def test_region_value_comes_from_the_environment_configuration(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """``region`` holds the region declared in the configuration."""
    template: Template = request.getfixturevalue(fixture_name)

    prefix = environment_path_prefix(config.project, config.env_name)
    region_parameter = _parameters_by_name(template)[
        f"{prefix}{PARAMETER_KEYS['AWS_REGION']}"
    ]

    assert region_parameter["Value"] == config.region


# ----------------------------------------------------------------------
# no value read at synthesis time
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("fixture_name", "config"),
    [("dev_template", get_dev_config()), ("prod_template", get_prod_config())],
)
def test_cross_stack_values_resolve_to_references_not_literals(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """Values from other constructs stay CloudFormation references."""
    template: Template = request.getfixturevalue(fixture_name)

    parameters = _parameters_by_name(template)
    prefix = environment_path_prefix(config.project, config.env_name)

    for variable in CROSS_STACK_VARIABLES:
        value = parameters[f"{prefix}{PARAMETER_KEYS[variable]}"]["Value"]
        # A resolved reference is an intrinsic (Ref / Fn::GetAtt / Fn::Join),
        # never a literal baked in at synthesis time.
        assert isinstance(value, dict), f"{variable} was resolved to a literal: {value}"
        intrinsic = next(iter(value))
        assert intrinsic == "Ref" or intrinsic.startswith("Fn::"), (
            f"{variable} is not a CloudFormation reference: {value}"
        )


@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_template_contains_no_synth_time_parameter_lookup(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """No ``{{resolve:ssm:`` marker: synthesis needs no credentials."""
    template: Template = request.getfixturevalue(fixture_name)

    assert "{{resolve:ssm:" not in json.dumps(template.to_json())


# ----------------------------------------------------------------------
# the path prefix is the isolation unit
# ----------------------------------------------------------------------
def test_dev_and_prod_parameter_names_share_no_prefix(
    dev_template: Template, prod_template: Template
) -> None:
    """No Environment's path can match another Environment's path."""
    dev_config, prod_config = get_dev_config(), get_prod_config()
    dev_prefix = environment_path_prefix(dev_config.project, dev_config.env_name)
    prod_prefix = environment_path_prefix(prod_config.project, prod_config.env_name)

    dev_names = set(_parameters_by_name(dev_template))
    prod_names = set(_parameters_by_name(prod_template))

    assert dev_prefix != prod_prefix
    assert not dev_names & prod_names
    assert all(name.startswith(dev_prefix) for name in dev_names)
    assert all(name.startswith(prod_prefix) for name in prod_names)
    # Neither prefix is contained in the other, so a wildcard on one Environment
    # never matches a parameter of the other one.
    assert not dev_prefix.startswith(prod_prefix)
    assert not prod_prefix.startswith(dev_prefix)
    assert not any(name.startswith(prod_prefix) for name in dev_names)
    assert not any(name.startswith(dev_prefix) for name in prod_names)


def test_arn_pattern_scopes_the_task_role_to_a_single_environment() -> None:
    """The exposed ARN pattern only covers its own Environment."""
    app = App()
    patterns = {}
    for config in (get_dev_config(), get_prod_config()):
        stack = Stack(
            app,
            f"Arn-{config.env_name}",
            env={"account": "111111111111", "region": "eu-west-1"},
        )
        parameters = EnvironmentParameters(
            stack,
            "EnvironmentParameters",
            config=config,
            backend_api_url="http://example.com",
            cognito_user_pool_id="eu-west-1_pool",
            cognito_client_id="client",
        )
        patterns[config.env_name] = parameters.parameter_arn_pattern
        assert parameters.path_prefix == environment_path_prefix(
            config.project, config.env_name
        )
        assert set(parameters.parameters) == set(PARAMETER_KEYS)

    assert patterns["dev"].endswith("parameter/config/awsdemo/dev/*")
    assert patterns["prod"].endswith("parameter/config/awsdemo/prod/*")
    # The wildcard of one Environment does not cover the other's prefix.
    assert "awsdemo/prod/" not in patterns["dev"]
    assert "awsdemo/dev/" not in patterns["prod"]


# ----------------------------------------------------------------------
# no key uses a prefix Parameter_Store reserves
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_no_parameter_name_uses_a_reserved_prefix(env_name: str) -> None:
    """Parameter_Store reserves the ``aws`` and ``ssm`` prefixes.

    The check applies to the whole name once the leading slash is dropped, not to
    each sub-path: ``/awsdemo/dev/region`` is refused because ``awsdemo`` starts
    with ``aws``. Synthesis cannot detect it — the template is well formed and
    ``cdk synth`` succeeds — so this is the only place the constraint can be
    enforced before a deployment.
    """
    config = get_dev_config() if env_name == "dev" else get_prod_config()
    prefix = environment_path_prefix(config.project, config.env_name)

    for key in PARAMETER_KEYS.values():
        name = f"{prefix}{key}"
        normalized = name.lstrip("/").lower()
        for reserved in RESERVED_PARAMETER_PREFIXES:
            assert not normalized.startswith(reserved), (
                f"the parameter name {name!r} starts with the reserved prefix "
                f"{reserved!r}: PutParameter would reject it at deployment time"
            )


@pytest.mark.parametrize(
    "name",
    [
        "/awsdemo/dev/region",       # the project name itself starts with "aws"
        "/aws/anything",
        "AWSDEMO/dev/region",        # case-insensitive
        "/ssm/config",
        "/ssm-private/value",
    ],
)
def test_reserved_parameter_names_are_rejected(name: str) -> None:
    """The guard rejects a reserved name regardless of case or slash."""
    with pytest.raises(ValueError) as error:
        validate_parameter_name(name)

    assert name in str(error.value)
    assert "reserved" in str(error.value)


@pytest.mark.parametrize(
    "name",
    ["/config/awsdemo/dev/region", "/config/awsdemo/prod/backend-api-url"],
)
def test_namespaced_parameter_names_are_accepted(name: str) -> None:
    """The namespace keeps the project name clear of the reserved prefix."""
    validate_parameter_name(name)


def test_the_namespace_is_what_keeps_the_path_valid() -> None:
    """Without the leading namespace the path would be rejected.

    Pins the reason the segment exists, so it is not removed as decoration.
    """
    config = get_dev_config()

    validate_parameter_name(environment_path_prefix(config.project, config.env_name))
    assert PARAMETER_NAMESPACE == "config"

    with pytest.raises(ValueError):
        validate_parameter_name(f"/{config.project}/{config.env_name}/region")


def test_the_region_key_still_injects_the_aws_region_variable() -> None:
    """Renaming the key leaves the container variable untouched.

    The Sample_Application reads ``AWS_REGION``; only the Parameter_Store path
    changed, so the mapping must keep the original variable name.
    """
    assert PARAMETER_KEYS["AWS_REGION"] == "region"
