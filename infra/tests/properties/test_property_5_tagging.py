# Feature: aws-devops-infrastructure, Property 5: Complete resource tagging —
# For every generated valid Environment configuration, all taggable resources in
# the synthesized templates include the `Project` and `Environment` tags, and the
# `Environment` value matches the Environment name from the configuration.
"""Property 5: Complete resource tagging.

**Validates: Requirements 8.7**

Consumes the same strategy and the same memoized synthesis as properties 3 and 4
(:mod:`tests.properties.synthesized_templates`), so each generated Environment
configuration is synthesized only once for the three template properties.

Over the resources of the 6 Environment stacks, the property checks that every
resource that *supports* tags carries ``Project`` (with value ``config.project``)
and ``Environment`` (with value ``config.env_name``), which is what
``Tags.of(stack)`` in ``app.py`` must propagate.

Two tag encodings are accepted, because CloudFormation is not uniform:

* the **list** form ``Tags: [{"Key": ..., "Value": ...}]``, used by the vast
  majority of types (VPC, subnets, RDS, ECS, ECR, ALB, IAM roles, ...);
* the **map** form ``{"Project": ..., "Environment": ...}``, used by the types
  that expose tags under their own property name — Cognito publishes them as
  ``UserPoolTags`` (:data:`TAG_MAP_PROPERTIES`).

Resource types with no tag support in CloudFormation are excluded through
:data:`UNTAGGABLE_RESOURCE_TYPES`, an explicit list that justifies each entry.
The exclusion is *conditional*: if one of those types ever declares a tag
container (for example an ``AWS::ECS::TaskDefinition`` that does receive
``Tags``), it is verified anyway instead of being silently skipped, so the list
can never hide a regression. Outputs are not resources and are therefore never
inspected here (they carry no tags).
"""

from collections.abc import Iterator, Mapping

from hypothesis import given, settings

from app import ENVIRONMENT_TAG, PROJECT_TAG
from config.environments import EnvironmentConfig
from tests.properties.synthesized_templates import (
    SynthesizedEnvironment,
    iter_resources,
    synthesize_environment,
    valid_env_configs,
)

#: Standard property holding the list form of the tags.
TAGS_PROPERTY = "Tags"

#: Types that publish their tags as a **map** under their own property name,
#: instead of the standard ``Tags`` list.
#:
#: * ``AWS::Cognito::UserPool`` → ``UserPoolTags``: Cognito models the tags as
#:   an object ``{"Project": "...", "Environment": "..."}``.
TAG_MAP_PROPERTIES = {
    "AWS::Cognito::UserPool": "UserPoolTags",
}

#: Resource types that CloudFormation does not allow to be tagged, so Req 8.7
#: ("100% of the resources that support tags") does not apply to them. Each
#: entry is justified individually; the exclusion only applies when the resource
#: declares no tag container at all (see ``_tag_container``).
#:
#: * ``AWS::CDK::Metadata``: synthetic resource that CDK adds to report the
#:   construct versions used; it provisions nothing.
#: * ``AWS::IAM::Policy``: an identity policy attached to roles/users; the
#:   taggable entity is the role, not the policy.
#: * ``AWS::EC2::SecurityGroupIngress``: an individual rule of a security group;
#:   the taggable entity is the ``AWS::EC2::SecurityGroup``.
#: * ``AWS::EC2::Route``, ``AWS::EC2::SubnetRouteTableAssociation``,
#:   ``AWS::EC2::VPCGatewayAttachment``: entries and attachments of the routing
#:   model; the taggable entities are the route table, the subnet and the
#:   internet gateway.
#: * ``AWS::ElasticLoadBalancingV2::Listener``,
#:   ``AWS::ElasticLoadBalancingV2::ListenerRule``: routing configuration of the
#:   load balancer; the taggable entities are the load balancer and the target
#:   groups.
#: * ``AWS::Route53::RecordSet``: a DNS record; only the hosted zone is
#:   taggable (and it is not managed by this Infrastructure).
#: * ``AWS::SNS::Subscription``: a subscription to a topic; the taggable entity
#:   is the ``AWS::SNS::Topic``.
#: * ``AWS::SecretsManager::SecretTargetAttachment``: links a secret with the
#:   database that rotates it; the taggable entity is the secret.
#: * ``AWS::Cognito::UserPoolClient``: an App Client of the User Pool; only the
#:   pool itself accepts tags (through ``UserPoolTags``).
UNTAGGABLE_RESOURCE_TYPES = frozenset(
    {
        "AWS::CDK::Metadata",
        "AWS::IAM::Policy",
        "AWS::EC2::SecurityGroupIngress",
        "AWS::EC2::Route",
        "AWS::EC2::SubnetRouteTableAssociation",
        "AWS::EC2::VPCGatewayAttachment",
        "AWS::ElasticLoadBalancingV2::Listener",
        "AWS::ElasticLoadBalancingV2::ListenerRule",
        "AWS::Route53::RecordSet",
        "AWS::SNS::Subscription",
        "AWS::SecretsManager::SecretTargetAttachment",
        "AWS::Cognito::UserPoolClient",
    }
)

#: Resource types that must always appear tagged in an Environment, whatever the
#: generated configuration. They pin the property to the resources that actually
#: provision the Infrastructure, so it cannot pass vacuously if the synthesis
#: stops emitting them or the exclusion list grows too much.
REQUIRED_TAGGED_TYPES = frozenset(
    {
        "AWS::EC2::VPC",
        "AWS::EC2::Subnet",
        "AWS::EC2::SecurityGroup",
        "AWS::ECR::Repository",
        "AWS::Cognito::UserPool",
        "AWS::RDS::DBInstance",
        "AWS::SecretsManager::Secret",
        "AWS::ECS::Cluster",
        "AWS::ECS::Service",
        "AWS::ElasticLoadBalancingV2::LoadBalancer",
        "AWS::Logs::LogGroup",
        "AWS::IAM::Role",
        "AWS::SNS::Topic",
    }
)


def _tag_container(resource: dict) -> object | None:
    """Returns the tag container declared by the resource, or ``None``.

    Looks first at the type-specific property (:data:`TAG_MAP_PROPERTIES`) and
    then at the standard ``Tags`` property.
    """
    properties = resource.get("Properties") or {}
    map_property = TAG_MAP_PROPERTIES.get(resource.get("Type", ""))
    if map_property is not None and map_property in properties:
        return properties[map_property]
    return properties.get(TAGS_PROPERTY)


def _tags_as_map(container: object) -> dict[str, object]:
    """Normalizes the list form and the map form into a ``{key: value}`` dict."""
    if isinstance(container, Mapping):
        return dict(container)
    if isinstance(container, list):
        return {
            entry["Key"]: entry.get("Value")
            for entry in container
            if isinstance(entry, Mapping) and isinstance(entry.get("Key"), str)
        }
    return {}


def _iter_taggable_resources(
    env: SynthesizedEnvironment,
) -> Iterator[tuple[str, str, str, object | None]]:
    """Yields ``(domain, logical id, type, tag container)`` per taggable resource.

    A resource is skipped only when its type has no tag support **and** it
    declares no tag container, so an excluded type that does receive tags is
    still verified.
    """
    for domain, logical_id, resource in iter_resources(env):
        resource_type = resource.get("Type", "")
        container = _tag_container(resource)
        if container is None and resource_type in UNTAGGABLE_RESOURCE_TYPES:
            continue
        yield domain, logical_id, resource_type, container


# Feature: aws-devops-infrastructure, Property 5: Complete resource tagging
@settings(max_examples=100, deadline=None)
@given(config=valid_env_configs())
def test_property_5_every_taggable_resource_has_project_and_environment_tags(
    config: EnvironmentConfig,
) -> None:
    """Every taggable resource carries ``Project`` and ``Environment`` (Req 8.7)."""
    env = synthesize_environment(config)

    verified_types: set[str] = set()

    for domain, logical_id, resource_type, container in _iter_taggable_resources(env):
        assert container is not None, (
            f"resource '{logical_id}' ({resource_type}) of stack '{domain}' of "
            f"Environment '{config.env_name}' declares no tags, and its type is "
            "not in the list of types without tag support"
        )

        tags = _tags_as_map(container)
        location = (
            f"resource '{logical_id}' ({resource_type}) of stack '{domain}' of "
            f"Environment '{config.env_name}'"
        )

        for tag_key, expected in (
            (PROJECT_TAG, config.project),
            (ENVIRONMENT_TAG, config.env_name),
        ):
            assert tag_key in tags, (
                f"{location} is missing the '{tag_key}' tag; "
                f"declared tags: {sorted(tags)}"
            )
            assert tags[tag_key] == expected, (
                f"{location} declares '{tag_key}' = {tags[tag_key]!r} "
                f"instead of {expected!r}"
            )

        verified_types.add(resource_type)

    missing_types = sorted(REQUIRED_TAGGED_TYPES - verified_types)
    assert not missing_types, (
        f"Environment '{config.env_name}' produced no tagged resource of the "
        f"types {missing_types}: the property would hold vacuously over them"
    )
