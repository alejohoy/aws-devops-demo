"""Unit assertion tests over the authentication stack template.

They synthesize ``AuthStack`` for the dev and prod Environments and verify the
resulting declarative configuration with ``aws_cdk.assertions``:

- the password policy defined in the IaC: minimum length of 8 characters and at
  least one uppercase letter, one lowercase letter, one number and one special
  character (Req 5.3);
- an independent User Pool and App Client per Environment, with names of their
  own Environment and no resources shared between them (Req 5.5);
- the validity of the issued JWTs taken from the Environment configuration:
  access and identity tokens with ``token_validity_minutes`` and refresh token
  with the validity in days declared by the stack (Req 5.6).
"""

import dataclasses

import pytest
from aws_cdk import App
from aws_cdk.assertions import Match, Template

from config.environments import EnvironmentConfig, get_dev_config, get_prod_config
from config.validation import normalize_config, validate_config
from stacks.auth_stack import REFRESH_TOKEN_VALIDITY_DAYS, AuthStack

MINIMUM_PASSWORD_LENGTH = 8


# ----------------------------------------------------------------------
# Synthesis and template reading helpers
# ----------------------------------------------------------------------
def _synth(config: EnvironmentConfig) -> Template:
    """Synthesizes the authentication stack of the given Environment."""
    config = normalize_config(config)
    validate_config(config)
    app = App()
    stack = AuthStack(app, f"Auth-{config.env_name}", config=config)
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def dev_template() -> Template:
    return _synth(get_dev_config())


@pytest.fixture(scope="module")
def prod_template() -> Template:
    return _synth(get_prod_config())


def _user_pool(template: Template) -> dict:
    """Properties of the single User Pool of the template."""
    pools = template.find_resources("AWS::Cognito::UserPool")
    assert len(pools) == 1, f"a single User Pool was expected: {list(pools)}"
    return next(iter(pools.values()))["Properties"]


def _user_pool_client(template: Template) -> dict:
    """Properties of the single App Client of the template."""
    clients = template.find_resources("AWS::Cognito::UserPoolClient")
    assert len(clients) == 1, f"a single App Client was expected: {list(clients)}"
    return next(iter(clients.values()))["Properties"]


# ----------------------------------------------------------------------
# Req 5.3: password policy defined in the IaC
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_password_policy_requires_all_character_classes(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """At least 8 characters with uppercase, lowercase, number and symbol (Req 5.3)."""
    template = dev_template if env_name == "dev" else prod_template

    policy = _user_pool(template)["Policies"]["PasswordPolicy"]

    assert policy["MinimumLength"] == MINIMUM_PASSWORD_LENGTH
    assert policy["RequireUppercase"] is True
    assert policy["RequireLowercase"] is True
    assert policy["RequireNumbers"] is True
    assert policy["RequireSymbols"] is True


@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_password_policy_is_declared_in_the_template(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """The policy lives in the IaC, not in configuration outside the template (Req 5.3)."""
    template = dev_template if env_name == "dev" else prod_template

    template.has_resource_properties(
        "AWS::Cognito::UserPool",
        Match.object_like(
            {
                "Policies": {
                    "PasswordPolicy": Match.object_like(
                        {"MinimumLength": MINIMUM_PASSWORD_LENGTH}
                    )
                }
            }
        ),
    )


# ----------------------------------------------------------------------
# Req 5.6: JWT validity parameterized per Environment
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_token_validity_comes_from_environment_configuration(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """Access and id tokens expire according to ``token_validity_minutes`` (Req 5.6)."""
    template = dev_template if env_name == "dev" else prod_template
    config = get_dev_config() if env_name == "dev" else get_prod_config()

    client = _user_pool_client(template)

    assert client["AccessTokenValidity"] == config.token_validity_minutes
    assert client["IdTokenValidity"] == config.token_validity_minutes
    assert client["TokenValidityUnits"]["AccessToken"] == "minutes"
    assert client["TokenValidityUnits"]["IdToken"] == "minutes"


@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_refresh_token_validity_matches_the_configured_days(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """The refresh token expires after the 30 days declared in the IaC (Req 5.6).

    CDK expresses the refresh token validity in minutes in the template, so the
    30 days are equivalent to 43,200 minutes.
    """
    template = dev_template if env_name == "dev" else prod_template

    client = _user_pool_client(template)

    assert client["RefreshTokenValidity"] == REFRESH_TOKEN_VALIDITY_DAYS * 24 * 60
    assert client["TokenValidityUnits"]["RefreshToken"] == "minutes"


def test_custom_token_validity_is_reflected_in_the_template() -> None:
    """Changing the validity in the configuration changes the template (Req 5.6)."""
    config = dataclasses.replace(get_dev_config(), token_validity_minutes=15)

    client = _user_pool_client(_synth(config))

    assert client["AccessTokenValidity"] == 15
    assert client["IdTokenValidity"] == 15


# ----------------------------------------------------------------------
# Req 5.5: an independent Authentication_Service per Environment
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_each_environment_provisions_exactly_one_user_pool_and_client(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """Each Environment provisions its own pool and its own client (Req 5.5)."""
    template = dev_template if env_name == "dev" else prod_template
    config = get_dev_config() if env_name == "dev" else get_prod_config()

    template.resource_count_is("AWS::Cognito::UserPool", 1)
    template.resource_count_is("AWS::Cognito::UserPoolClient", 1)

    assert (
        _user_pool(template)["UserPoolName"]
        == f"{config.project}-{config.env_name}-users"
    )
    assert (
        _user_pool_client(template)["ClientName"]
        == f"{config.project}-{config.env_name}-web"
    )


def test_environments_do_not_share_user_pools(
    dev_template: Template, prod_template: Template
) -> None:
    """dev and prod share no users, tokens or configuration (Req 5.5)."""
    dev_pool_name = _user_pool(dev_template)["UserPoolName"]
    prod_pool_name = _user_pool(prod_template)["UserPoolName"]
    dev_client_name = _user_pool_client(dev_template)["ClientName"]
    prod_client_name = _user_pool_client(prod_template)["ClientName"]

    assert dev_pool_name != prod_pool_name
    assert dev_client_name != prod_client_name

    # The App Client of each Environment points to the pool of its own stack.
    for template in (dev_template, prod_template):
        pool_logical_id = next(iter(template.find_resources("AWS::Cognito::UserPool")))
        assert _user_pool_client(template)["UserPoolId"] == {"Ref": pool_logical_id}
