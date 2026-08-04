"""Synthesized CloudFormation templates, shared by properties 3, 4 and 5.

Properties 3 (absence of plaintext secrets), 4 (IAM policies without
wildcards) and 5 (complete tagging) are all stated over *the same* templates:
"for every generated valid Environment configuration, the synthesized
templates satisfy X". Synthesizing the 6 stacks of an Environment costs a few
tenths of a second, so doing it three times per iteration (once per property)
would be pure waste. This module centralizes:

1. :func:`valid_env_configs`, the Hypothesis strategy that generates
   Environment configurations that are **valid by construction**; and
2. :func:`synthesize_environment`, the synthesis of the 6 Environment stacks,
   memoized per configuration.

Because memoization is per configuration and the three properties share the
same strategy, the second and third properties reuse the templates already
synthesized by the first one for each repeated configuration, and repetitions
within a single property do not re-synthesize either.

Usage from a property test::

    from hypothesis import given, settings

    from tests.properties.synthesized_templates import (
        iter_resources,
        synthesize_environment,
        valid_env_configs,
    )

    @settings(max_examples=100, deadline=None)
    @given(config=valid_env_configs())
    def test_property_n(config):
        env = synthesize_environment(config)
        compute_template = env.templates[COMPUTE_DOMAIN]     # JSON dict
        for domain, logical_id, resource in iter_resources(env):
            ...

The returned templates are **shared and read-only**: since they are memoized,
any mutation would contaminate the other properties. Tests must only read them
(the helpers in this module never modify them).

Generation space
----------------
The space is restricted to the parameters that **change the structure of the
template**, keeping the 100 iterations required by the design: Environment name
(prod invariants), internet egress mode and count, presence of a domain (ACM
certificate and HTTPS listener), database Multi-AZ, notification channel (SNS
subscription) and instance counts. The remaining parameters are derived from the
Environment with valid values, which bounds the number of distinct
configurations and, together with memoization, the total number of syntheses.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType

from aws_cdk import App
from aws_cdk.assertions import Template
from hypothesis import strategies as st

from app import (
    AUTH_DOMAIN,
    COMPUTE_DOMAIN,
    DATABASE_DOMAIN,
    NETWORK_DOMAIN,
    OBSERVABILITY_DOMAIN,
    REPOSITORY_DOMAIN,
    create_environment_stacks,
)
from config.environments import EnvironmentConfig
from config.validation import PROD_ENV_NAME, normalize_config, validate_config

#: Domains of the 6 stacks of an Environment, in dependency order.
STACK_DOMAINS = (
    NETWORK_DOMAIN,
    REPOSITORY_DOMAIN,
    AUTH_DOMAIN,
    DATABASE_DOMAIN,
    COMPUTE_DOMAIN,
    OBSERVABILITY_DOMAIN,
)

#: Fixed account and region: they do not affect the structure of the template
#: and keeping them constant avoids redundant syntheses.
ACCOUNT = "123456789012"
REGION = "us-east-1"

#: Generated Environment names. Includes "prod" (invariants of Reqs 4.3, 4.6
#: and the snapshot removal policy) and non-production Environments.
ENV_NAMES = ("dev", "prod", "staging")

#: CIDR per Environment: validating a single Environment does not check
#: overlaps (property 1 covers that), but disjoint blocks are used anyway.
ENV_CIDRS = {
    "dev": "10.0.0.0/16",
    "prod": "10.1.0.0/16",
    "staging": "10.2.0.0/16",
}

#: Internet egress: coherent mode and number of NAT gateways (Req 1.5).
EGRESS_CHOICES = (("nat", 1), ("nat", 2), ("endpoints", 0))

#: Instance counts (backend, frontend), always >= 1 (Reqs 2.5, 2.7).
DESIRED_COUNT_CHOICES = ((1, 1), (2, 3))

#: Route 53 hosted zone used when the Environment declares a domain (Req 3.2).
HOSTED_ZONE_ID = "Z0123456789ABCDEFGHIJ"

#: Notification channel for the alarms (Req 9.5).
ALERT_EMAIL = "operations@example.com"


@dataclass(frozen=True)
class SynthesizedEnvironment:
    """Templates of the 6 stacks of an Environment, ready for inspection.

    Attributes:
        config: the normalized and validated Environment configuration.
        templates: the CloudFormation templates as JSON ``dict`` objects,
            indexed by stack domain (``network``, ``repository``, ``auth``,
            ``database``, ``compute``, ``observability``).
    """

    config: EnvironmentConfig
    templates: Mapping[str, dict]


@st.composite
def valid_env_configs(draw: st.DrawFn) -> EnvironmentConfig:
    """Generates valid, synthesizable Environment configurations.

    Every configuration is normalized (prod invariants, Req 4.6) and validated
    (Reqs 1.5, 1.7, 2.6, 2.7, 4.3) before being returned, so that the
    properties consuming it only observe the space of valid configurations.
    """
    env_name = draw(st.sampled_from(ENV_NAMES))
    is_prod = env_name == PROD_ENV_NAME
    egress_mode, nat_gateways = draw(st.sampled_from(EGRESS_CHOICES))
    backend_count, frontend_count = draw(st.sampled_from(DESIRED_COUNT_CHOICES))
    with_domain = draw(st.booleans())
    multi_az = draw(st.booleans())
    with_alert_email = draw(st.booleans())

    config = normalize_config(
        EnvironmentConfig(
            env_name=env_name,
            account=ACCOUNT,
            region=REGION,
            vpc_cidr=ENV_CIDRS[env_name],
            egress_mode=egress_mode,
            nat_gateways=nat_gateways,
            backend_desired_count=backend_count,
            frontend_desired_count=frontend_count,
            # Backup retention at the legal minimum of the Environment (Req 4.3).
            db_backup_retention_days=7 if is_prod else 1,
            db_instance_class="db.t4g.small" if is_prod else "db.t4g.micro",
            db_multi_az=multi_az,
            db_deletion_protection=is_prod,
            log_retention_days=30 if is_prod else 7,
            alert_email=ALERT_EMAIL if with_alert_email else None,
            domain_name=f"{env_name}.example.com" if with_domain else None,
            hosted_zone_id=HOSTED_ZONE_ID if with_domain else None,
        )
    )

    # The strategy only produces valid configurations: if this call raised,
    # the bug would be in the generation, not in the property.
    validate_config(config)
    return config


@lru_cache(maxsize=None)
def synthesize_environment(config: EnvironmentConfig) -> SynthesizedEnvironment:
    """Synthesizes the 6 Environment stacks and returns their templates.

    The result is memoized per configuration (``EnvironmentConfig`` is a frozen
    dataclass and therefore hashable), so that properties 3, 4 and 5 share a
    single synthesis per configuration.

    The fact that this function does not raise for any generated configuration
    implicitly verifies that every valid configuration synthesizes without
    errors (Req 6.2).
    """
    app = App()
    stacks = create_environment_stacks(app, config)
    templates = {
        domain: Template.from_stack(stacks[domain]).to_json() for domain in STACK_DOMAINS
    }
    return SynthesizedEnvironment(
        config=config, templates=MappingProxyType(templates)
    )


def iter_resources(
    env: SynthesizedEnvironment,
    resource_type: str | None = None,
) -> Iterator[tuple[str, str, dict]]:
    """Iterates over the resources of every Environment template.

    Yields ``(domain, logical id, resource)`` tuples, filtering by
    ``resource_type`` (for example ``"AWS::ECS::TaskDefinition"``) when given.
    """
    for domain in STACK_DOMAINS:
        resources = env.templates[domain].get("Resources", {})
        for logical_id, resource in resources.items():
            if resource_type is None or resource.get("Type") == resource_type:
                yield domain, logical_id, resource


def iter_outputs(env: SynthesizedEnvironment) -> Iterator[tuple[str, str, dict]]:
    """Iterates over the outputs of every template: ``(domain, name, output)``."""
    for domain in STACK_DOMAINS:
        for name, output in env.templates[domain].get("Outputs", {}).items():
            yield domain, name, output


def walk_strings(node: object, path: tuple[object, ...] = ()) -> Iterator[tuple[tuple, str]]:
    """Walks a template fragment and yields ``(path, string)`` per literal.

    The path accumulates the dictionary keys and list indices traversed, which
    lets the properties locate where each template literal appears (for
    example, to allow an exception in a specific property of a specific
    resource).
    """
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, Mapping):
        for key, value in node.items():
            yield from walk_strings(value, (*path, key))
    elif isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            yield from walk_strings(value, (*path, index))
