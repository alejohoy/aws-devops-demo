"""Unit assertion tests over the network stack template.

They synthesize ``NetworkStack`` for the dev and prod Environments and verify the
resulting declarative configuration with ``aws_cdk.assertions``:

- public, application and data subnets across 2 availability zones (Req 1.1);
- the data layer without a public IP nor a route to the internet, with ingress
  only from the Backend_API security group on the database port (Req 1.2);
- the Backend_API in private subnets with ingress only from the load balancer
  security group (Req 1.3);
- rules between internal components by security group reference, with no open
  ranges (Req 1.4);
- both ``egress_mode`` modes as examples: ``nat`` (NAT gateways in public
  subnets) and ``endpoints`` (no NAT, with VPC endpoints) — Req 1.5;
- ingress from 0.0.0.0/0 only towards the load balancer on HTTP and HTTPS
  (Req 1.6).
"""

import dataclasses
import json

import pytest
from aws_cdk import App
from aws_cdk.assertions import Match, Template

from config.environments import EnvironmentConfig, get_dev_config, get_prod_config
from config.validation import normalize_config, validate_config
from stacks.network_stack import (
    APP_SUBNET_GROUP,
    BACKEND_PORT,
    DATA_SUBNET_GROUP,
    DATABASE_PORT,
    FRONTEND_PORT,
    HTTP_PORT,
    HTTPS_PORT,
    PUBLIC_SUBNET_GROUP,
    NetworkStack,
)

ANY_IPV4 = "0.0.0.0/0"
SUBNET_NAME_TAG = "aws-cdk:subnet-name"


# ----------------------------------------------------------------------
# Synthesis and template reading helpers
# ----------------------------------------------------------------------
def _synth(config: EnvironmentConfig) -> Template:
    """Synthesizes the network stack of the given Environment."""
    config = normalize_config(config)
    validate_config(config)
    app = App()
    stack = NetworkStack(app, f"Network-{config.env_name}", config=config)
    return Template.from_stack(stack)


def _dev_endpoints_config() -> EnvironmentConfig:
    """dev with NAT-less egress, to exercise the ``endpoints`` mode (Req 1.5)."""
    return dataclasses.replace(
        get_dev_config(), egress_mode="endpoints", nat_gateways=0
    )


@pytest.fixture(scope="module")
def dev_template() -> Template:
    return _synth(get_dev_config())


@pytest.fixture(scope="module")
def prod_template() -> Template:
    return _synth(get_prod_config())


@pytest.fixture(scope="module")
def dev_endpoints_template() -> Template:
    return _synth(_dev_endpoints_config())


def _tag_value(resource: dict, key: str) -> str | None:
    for tag in resource["Properties"].get("Tags", []):
        if tag.get("Key") == key:
            return tag.get("Value")
    return None


def _subnets_by_group(template: Template, group: str) -> dict[str, dict]:
    """Subnets of the given group, indexed by logical id."""
    return {
        logical_id: resource
        for logical_id, resource in template.find_resources("AWS::EC2::Subnet").items()
        if _tag_value(resource, SUBNET_NAME_TAG) == group
    }


def _ref(value: object) -> str | None:
    """Logical id referenced by ``Ref`` or ``Fn::GetAtt``."""
    if isinstance(value, dict):
        if "Ref" in value:
            return value["Ref"]
        if "Fn::GetAtt" in value:
            return value["Fn::GetAtt"][0]
    return None


def _ingress_rules(template: Template) -> list[tuple[str, dict]]:
    """Ingress rules of the template as (target SG, rule) pairs.

    Covers both the rules inlined in ``SecurityGroupIngress`` and the standalone
    ``AWS::EC2::SecurityGroupIngress`` resources.
    """
    rules: list[tuple[str, dict]] = []
    for logical_id, resource in template.find_resources(
        "AWS::EC2::SecurityGroup"
    ).items():
        for rule in resource["Properties"].get("SecurityGroupIngress", []):
            rules.append((logical_id, rule))
    for resource in template.find_resources("AWS::EC2::SecurityGroupIngress").values():
        target = _ref(resource["Properties"].get("GroupId"))
        assert target is not None
        rules.append((target, resource["Properties"]))
    return rules


def _security_group_id(template: Template, name_suffix: str) -> str:
    """Logical id of the security group whose name ends with the suffix."""
    matches = [
        logical_id
        for logical_id, resource in template.find_resources(
            "AWS::EC2::SecurityGroup"
        ).items()
        if str(resource["Properties"].get("GroupName", "")).endswith(name_suffix)
    ]
    assert len(matches) == 1, f"a single SG '{name_suffix}' was expected: {matches}"
    return matches[0]


def _route_tables_of_group(template: Template, group: str) -> set[str]:
    """Route tables associated with the subnets of the given group."""
    subnet_ids = set(_subnets_by_group(template, group))
    route_tables: set[str] = set()
    for resource in template.find_resources(
        "AWS::EC2::SubnetRouteTableAssociation"
    ).values():
        if _ref(resource["Properties"]["SubnetId"]) in subnet_ids:
            route_table = _ref(resource["Properties"]["RouteTableId"])
            assert route_table is not None
            route_tables.add(route_table)
    return route_tables


def _default_routes(template: Template, route_tables: set[str]) -> list[dict]:
    """Routes towards 0.0.0.0/0 of the given route tables."""
    return [
        resource["Properties"]
        for resource in template.find_resources("AWS::EC2::Route").values()
        if _ref(resource["Properties"]["RouteTableId"]) in route_tables
        and resource["Properties"].get("DestinationCidrBlock") == ANY_IPV4
    ]


# ----------------------------------------------------------------------
# Req 1.1: subnets across at least 2 availability zones
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
@pytest.mark.parametrize(
    "group", [PUBLIC_SUBNET_GROUP, APP_SUBNET_GROUP, DATA_SUBNET_GROUP]
)
def test_each_subnet_group_spans_two_availability_zones(
    env_name: str,
    group: str,
    dev_template: Template,
    prod_template: Template,
) -> None:
    """Each layer has a subnet in 2 distinct AZs (Req 1.1)."""
    template = dev_template if env_name == "dev" else prod_template
    subnets = _subnets_by_group(template, group)

    assert len(subnets) == 2
    azs = {
        json.dumps(resource["Properties"]["AvailabilityZone"], sort_keys=True)
        for resource in subnets.values()
    }
    assert len(azs) == 2


@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_only_public_subnets_map_public_ip_on_launch(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """Only the public layer assigns a public IP automatically (Reqs 1.2, 1.3)."""
    template = dev_template if env_name == "dev" else prod_template

    for resource in _subnets_by_group(template, PUBLIC_SUBNET_GROUP).values():
        assert resource["Properties"]["MapPublicIpOnLaunch"] is True

    for group in (APP_SUBNET_GROUP, DATA_SUBNET_GROUP):
        for resource in _subnets_by_group(template, group).values():
            assert resource["Properties"].get("MapPublicIpOnLaunch", False) is False


# ----------------------------------------------------------------------
# Req 1.2: data layer with no route to the internet and ingress only from the backend
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_data_subnets_have_no_route_to_internet(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """The data subnets have no default route to the internet (Req 1.2)."""
    template = dev_template if env_name == "dev" else prod_template
    route_tables = _route_tables_of_group(template, DATA_SUBNET_GROUP)

    assert route_tables  # the subnets exist and are associated
    assert _default_routes(template, route_tables) == []


@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_database_accepts_only_backend_security_group_on_db_port(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """The database SG only admits the Backend_API on 5432 (Reqs 1.2, 1.4)."""
    template = dev_template if env_name == "dev" else prod_template
    database_sg = _security_group_id(template, "-sg-database")
    backend_sg = _security_group_id(template, "-sg-backend")

    rules = [rule for target, rule in _ingress_rules(template) if target == database_sg]

    assert len(rules) == 1
    (rule,) = rules
    assert _ref(rule.get("SourceSecurityGroupId")) == backend_sg
    assert rule["FromPort"] == DATABASE_PORT
    assert rule["ToPort"] == DATABASE_PORT
    assert "CidrIp" not in rule
    # No open egress from the data layer.
    template.has_resource_properties(
        "AWS::EC2::SecurityGroup",
        Match.object_like(
            {
                "GroupName": Match.string_like_regexp(r".*-sg-database$"),
                "SecurityGroupEgress": [
                    Match.object_like({"CidrIp": "255.255.255.255/32"})
                ],
            }
        ),
    )


# ----------------------------------------------------------------------
# Reqs 1.3, 1.4: private compute with ingress by SG reference
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
@pytest.mark.parametrize(
    ("sg_suffix", "port"),
    [("-sg-backend", BACKEND_PORT), ("-sg-frontend", FRONTEND_PORT)],
)
def test_compute_accepts_only_load_balancer_security_group(
    env_name: str,
    sg_suffix: str,
    port: int,
    dev_template: Template,
    prod_template: Template,
) -> None:
    """Backend_API and Frontend only admit the load balancer (Reqs 1.3, 1.4)."""
    template = dev_template if env_name == "dev" else prod_template
    target_sg = _security_group_id(template, sg_suffix)
    alb_sg = _security_group_id(template, "-sg-alb")

    rules = [rule for target, rule in _ingress_rules(template) if target == target_sg]

    assert len(rules) == 1
    (rule,) = rules
    assert _ref(rule.get("SourceSecurityGroupId")) == alb_sg
    assert rule["FromPort"] == port
    assert rule["ToPort"] == port
    assert "CidrIp" not in rule


@pytest.mark.parametrize("env_name", ["dev", "prod", "dev-endpoints"])
def test_internal_rules_never_use_open_cidr_ranges(
    env_name: str,
    dev_template: Template,
    prod_template: Template,
    dev_endpoints_template: Template,
) -> None:
    """No internal rule uses 0.0.0.0/0 as a source (Req 1.4)."""
    template = {
        "dev": dev_template,
        "prod": prod_template,
        "dev-endpoints": dev_endpoints_template,
    }[env_name]
    alb_sg = _security_group_id(template, "-sg-alb")

    for target, rule in _ingress_rules(template):
        if target == alb_sg:
            continue
        assert rule.get("CidrIp") != ANY_IPV4
        assert rule.get("CidrIpv6") is None
        assert _ref(rule.get("SourceSecurityGroupId")) is not None


# ----------------------------------------------------------------------
# Req 1.6: ingress from the internet only towards the load balancer
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod", "dev-endpoints"])
def test_only_load_balancer_is_open_to_internet_on_http_and_https(
    env_name: str,
    dev_template: Template,
    prod_template: Template,
    dev_endpoints_template: Template,
) -> None:
    """Only the ALB SG opens 0.0.0.0/0, and only on HTTP and HTTPS (Req 1.6)."""
    template = {
        "dev": dev_template,
        "prod": prod_template,
        "dev-endpoints": dev_endpoints_template,
    }[env_name]
    alb_sg = _security_group_id(template, "-sg-alb")

    open_rules = [
        (target, rule)
        for target, rule in _ingress_rules(template)
        if rule.get("CidrIp") == ANY_IPV4
    ]

    assert {target for target, _ in open_rules} == {alb_sg}
    assert {rule["FromPort"] for _, rule in open_rules} == {HTTP_PORT, HTTPS_PORT}
    assert all(rule["IpProtocol"] == "tcp" for _, rule in open_rules)


# ----------------------------------------------------------------------
# Req 1.5: both egress modes as examples
# ----------------------------------------------------------------------
@pytest.mark.parametrize(("env_name", "expected_nat_gateways"), [("dev", 1), ("prod", 2)])
def test_nat_egress_mode_places_nat_gateways_in_public_subnets(
    env_name: str,
    expected_nat_gateways: int,
    dev_template: Template,
    prod_template: Template,
) -> None:
    """``nat`` mode: NAT gateways in public subnets and no VPC endpoints (Req 1.5)."""
    template = dev_template if env_name == "dev" else prod_template
    public_subnets = set(_subnets_by_group(template, PUBLIC_SUBNET_GROUP))

    nat_gateways = template.find_resources("AWS::EC2::NatGateway")
    assert len(nat_gateways) == expected_nat_gateways
    for resource in nat_gateways.values():
        assert _ref(resource["Properties"]["SubnetId"]) in public_subnets

    assert template.find_resources("AWS::EC2::VPCEndpoint") == {}

    # The application layer reaches the internet through NAT, not through the
    # internet gateway.
    app_routes = _default_routes(template, _route_tables_of_group(template, APP_SUBNET_GROUP))
    assert len(app_routes) == 2
    assert all("NatGatewayId" in route for route in app_routes)
    assert all("GatewayId" not in route for route in app_routes)


def test_endpoints_egress_mode_replaces_nat_with_vpc_endpoints(
    dev_endpoints_template: Template,
) -> None:
    """``endpoints`` mode: no NAT, with interface and gateway endpoints (Req 1.5)."""
    template = dev_endpoints_template

    assert template.find_resources("AWS::EC2::NatGateway") == {}
    assert _default_routes(
        template, _route_tables_of_group(template, APP_SUBNET_GROUP)
    ) == []

    endpoints = template.find_resources("AWS::EC2::VPCEndpoint")
    types = [resource["Properties"]["VpcEndpointType"] for resource in endpoints.values()]
    assert sorted(types) == ["Gateway", "Interface", "Interface", "Interface", "Interface"]

    app_subnets = set(_subnets_by_group(template, APP_SUBNET_GROUP))
    endpoints_sg = _security_group_id(template, "-sg-vpc-endpoints")
    for resource in endpoints.values():
        properties = resource["Properties"]
        if properties["VpcEndpointType"] != "Interface":
            continue
        assert properties["PrivateDnsEnabled"] is True
        assert {_ref(subnet) for subnet in properties["SubnetIds"]} <= app_subnets
        assert {_ref(group) for group in properties["SecurityGroupIds"]} == {endpoints_sg}


def test_endpoints_security_group_allows_only_compute_security_groups(
    dev_endpoints_template: Template,
) -> None:
    """The endpoints only accept HTTPS from the Frontend and the Backend_API (Reqs 1.4, 1.5)."""
    template = dev_endpoints_template
    endpoints_sg = _security_group_id(template, "-sg-vpc-endpoints")
    expected_sources = {
        _security_group_id(template, "-sg-frontend"),
        _security_group_id(template, "-sg-backend"),
    }

    rules = [rule for target, rule in _ingress_rules(template) if target == endpoints_sg]

    assert len(rules) == 2
    assert {_ref(rule["SourceSecurityGroupId"]) for rule in rules} == expected_sources
    assert {rule["FromPort"] for rule in rules} == {HTTPS_PORT}


# ----------------------------------------------------------------------
# Req 1.7: one VPC per Environment with distinct CIDRs
# ----------------------------------------------------------------------
def test_each_environment_gets_its_own_vpc_cidr(
    dev_template: Template, prod_template: Template
) -> None:
    """Each Environment provisions its own VPC with a distinct CIDR (Req 1.7)."""
    dev_template.resource_count_is("AWS::EC2::VPC", 1)
    prod_template.resource_count_is("AWS::EC2::VPC", 1)

    dev_template.has_resource_properties(
        "AWS::EC2::VPC", Match.object_like({"CidrBlock": get_dev_config().vpc_cidr})
    )
    prod_template.has_resource_properties(
        "AWS::EC2::VPC", Match.object_like({"CidrBlock": get_prod_config().vpc_cidr})
    )
