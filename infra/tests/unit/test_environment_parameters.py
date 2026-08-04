"""Unit assertion tests over the reusable ``EnvironmentParameters`` construct.

They synthesize the construct twice inside a minimal supporting stack, varying
only the Environment configuration, and verify over the resulting template:

- exactly one ``AWS::SSM::Parameter`` per documented key, with the expected name
  under ``/{project}/{environment}/`` (Req 13.1);
- every parameter of type ``String`` in the standard tier, with no
  ``SecureString`` anywhere in the template, because the construct publishes
  non-sensitive configuration only (Req 13.2);
- the value of ``aws-region`` taken from ``EnvironmentConfig``, which stays the
  single source of truth in code for the initial values (Req 6.9);
- the values that come from other constructs of the Environment (public URL and
  Authentication_Service identifiers) resolving to CloudFormation references
  instead of literals, and no ``{{resolve:ssm:`` marker in the template, so
  synthesis reads no Parameter_Store value and needs no AWS credentials
  (Req 13.4);
- the dev and prod parameter names sharing no prefix, and the ARN pattern used
  to scope the task role statement matching one Environment's path only
  (Reqs 13.1, 13.5).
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
    EnvironmentParameters,
)
from config.environments import EnvironmentConfig, get_dev_config, get_prod_config

PARAMETER_TYPE = "AWS::SSM::Parameter"

#: Variables whose value the construct cannot derive: they come from other
#: constructs of the same Environment and must stay references (Req 13.4).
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
    """Expected full path of the 4 documented keys (Req 13.1)."""
    prefix = f"/{config.project}/{config.env_name}/"
    return {f"{prefix}{key}" for key in PARAMETER_KEYS.values()}


# ----------------------------------------------------------------------
# Req 13.1: one parameter per documented key, under the Environment's path
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("fixture_name", "config"),
    [("dev_template", get_dev_config()), ("prod_template", get_prod_config())],
)
def test_creates_one_parameter_per_documented_key_under_the_environment_path(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """Exactly the 4 documented parameters, named by convention (Req 13.1)."""
    template: Template = request.getfixturevalue(fixture_name)

    template.resource_count_is(PARAMETER_TYPE, len(PARAMETER_KEYS))
    assert len(PARAMETER_KEYS) == 4

    assert set(_parameters_by_name(template)) == _expected_names(config)


# ----------------------------------------------------------------------
# Req 13.2: plain String parameters, never SecureString
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_template", "prod_template"])
def test_every_parameter_is_a_plain_string_in_the_standard_tier(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Non-sensitive configuration only: no ``SecureString`` (Req 13.2)."""
    template: Template = request.getfixturevalue(fixture_name)

    for name, properties in _parameters_by_name(template).items():
        assert properties["Type"] == "String", name
        assert properties["Tier"] == "Standard", name

    # Not even as a string inside another resource: the Database credentials stay
    # in Secrets_Manager (Reqs 4.4, 13.2).
    assert "SecureString" not in json.dumps(template.to_json())


# ----------------------------------------------------------------------
# Req 6.9: the configuration declaration is the source of truth
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("fixture_name", "config"),
    [("dev_template", get_dev_config()), ("prod_template", get_prod_config())],
)
def test_region_value_comes_from_the_environment_configuration(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """``aws-region`` holds the region declared in the configuration (Req 6.9)."""
    template: Template = request.getfixturevalue(fixture_name)

    prefix = f"/{config.project}/{config.env_name}/"
    region_parameter = _parameters_by_name(template)[
        f"{prefix}{PARAMETER_KEYS['AWS_REGION']}"
    ]

    assert region_parameter["Value"] == config.region


# ----------------------------------------------------------------------
# Req 13.4: no value read at synthesis time
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("fixture_name", "config"),
    [("dev_template", get_dev_config()), ("prod_template", get_prod_config())],
)
def test_cross_stack_values_resolve_to_references_not_literals(
    fixture_name: str, config: EnvironmentConfig, request: pytest.FixtureRequest
) -> None:
    """Values from other constructs stay CloudFormation references (Req 13.4)."""
    template: Template = request.getfixturevalue(fixture_name)

    parameters = _parameters_by_name(template)
    prefix = f"/{config.project}/{config.env_name}/"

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
    """No ``{{resolve:ssm:`` marker: synthesis needs no credentials (Req 13.4)."""
    template: Template = request.getfixturevalue(fixture_name)

    assert "{{resolve:ssm:" not in json.dumps(template.to_json())


# ----------------------------------------------------------------------
# Reqs 13.1, 13.5: the path prefix is the isolation unit
# ----------------------------------------------------------------------
def test_dev_and_prod_parameter_names_share_no_prefix(
    dev_template: Template, prod_template: Template
) -> None:
    """No Environment's path can match another Environment's (Reqs 13.1, 13.5)."""
    dev_config, prod_config = get_dev_config(), get_prod_config()
    dev_prefix = f"/{dev_config.project}/{dev_config.env_name}/"
    prod_prefix = f"/{prod_config.project}/{prod_config.env_name}/"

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
    """The exposed ARN pattern only covers its own Environment (Req 13.5)."""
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
        assert parameters.path_prefix == f"/{config.project}/{config.env_name}/"
        assert set(parameters.parameters) == set(PARAMETER_KEYS)

    assert patterns["dev"].endswith("parameter/awsdemo/dev/*")
    assert patterns["prod"].endswith("parameter/awsdemo/prod/*")
    # The wildcard of one Environment does not cover the other's prefix.
    assert "awsdemo/prod/" not in patterns["dev"]
    assert "awsdemo/dev/" not in patterns["prod"]
