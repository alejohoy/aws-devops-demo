"""Property 1: correctness of the per-Environment configuration validation.

Generates arbitrary configurations (instance counts, CIDRs and backup
retention days) and verifies that ``config/validation.py`` accepts them if and
only if they satisfy every design rule, rejecting invalid ones with
``ConfigValidationError`` before instantiating or synthesizing any stack.

The expected value is computed with an independent oracle: each value is
generated labelled as valid or invalid by construction, so the expectation does
not depend on the implementation under test.
"""

import dataclasses
import ipaddress

from hypothesis import event, given, settings
from hypothesis import strategies as st

import pytest

from config.environments import EnvironmentConfig, get_dev_config
from config.validation import (
    ConfigValidationError,
    validate_config,
    validate_environments,
)

#: Environment names used in generation (includes prod to exercise the
#: stricter retention minimum of Req 4.3).
ENV_NAMES = ["dev", "prod", "staging", "qa"]

#: CIDR values that are malformed by construction (Req 1.7).
INVALID_CIDRS = [
    "10.0.0.1/16",      # host bits present (strict=False would be valid)
    "999.0.0.0/16",     # octet out of range
    "10.0.0.0/33",      # impossible prefix length
    "10.0.0.0/8/16",    # malformed format
    "not-a-cidr",
    "",
    "fd00::/8",         # IPv6: well formed but not IPv4
]


def _valid_count() -> st.SearchStrategy[int]:
    """Valid instance counts: integers >= 1 (Reqs 2.5, 2.7)."""
    return st.integers(min_value=1, max_value=8)


def _invalid_count() -> st.SearchStrategy[object]:
    """Invalid counts: lower than 1 or not integers (Req 2.7)."""
    return st.one_of(
        st.integers(min_value=-5, max_value=0),
        st.sampled_from([0.5, 1.0, 2.5]),
        st.booleans(),
        st.sampled_from(["1", None]),
    )


def _valid_cidr() -> st.SearchStrategy[str]:
    """Well-formed IPv4 CIDRs; they may overlap each other on purpose."""
    return st.one_of(
        st.integers(min_value=0, max_value=4).map(lambda b: f"10.{b}.0.0/16"),
        st.tuples(
            st.integers(min_value=0, max_value=4),
            st.integers(min_value=0, max_value=2),
        ).map(lambda bc: f"10.{bc[0]}.{bc[1]}.0/24"),
    )


def _biased_valid() -> st.SearchStrategy[bool]:
    """Biased validity flag (75% valid) for each generated rule."""
    return st.sampled_from([True, True, True, False])


@st.composite
def _env_spec(
    draw: st.DrawFn, env_name: str, *, force_valid: bool = False, cidr: str | None = None
) -> tuple[EnvironmentConfig, bool]:
    """Generates a configuration together with its expected validity.

    With ``force_valid`` every parameter is generated inside the valid space;
    ``cidr`` allows pinning a block that does not overlap the ones of the rest
    of the set.
    """
    # The flags are biased towards "valid" so that both directions of the
    # "if and only if" are well covered (with three independent rules,
    # equiprobable booleans would make the fully valid case rare).
    backend_valid = True if force_valid else draw(_biased_valid())
    backend_count = draw(_valid_count() if backend_valid else _invalid_count())

    frontend_valid = True if force_valid else draw(_biased_valid())
    frontend_count = draw(_valid_count() if frontend_valid else _invalid_count())

    cidr_valid = True if force_valid else draw(_biased_valid())
    if cidr is not None:
        vpc_cidr = cidr
    else:
        vpc_cidr = draw(_valid_cidr() if cidr_valid else st.sampled_from(INVALID_CIDRS))

    retention_minimum = 7 if env_name == "prod" else 1
    if force_valid:
        retention = draw(st.integers(min_value=retention_minimum, max_value=35))
    else:
        retention = draw(st.integers(min_value=-2, max_value=35))
    retention_valid = retention >= retention_minimum

    config = dataclasses.replace(
        get_dev_config(),
        env_name=env_name,
        vpc_cidr=vpc_cidr,
        backend_desired_count=backend_count,
        frontend_desired_count=frontend_count,
        db_backup_retention_days=retention,
    )
    expected_valid = (
        backend_valid and frontend_valid and cidr_valid and retention_valid
    )
    return config, expected_valid


@st.composite
def _env_specs(draw: st.DrawFn) -> list[tuple[EnvironmentConfig, bool]]:
    """Generates 1 to 3 Environments, aiming at valid and invalid sets.

    Half of the cases aim at a fully valid set (unique names, parameters in
    range and disjoint CIDRs) and the other half at arbitrary values that may
    violate any rule, including duplicated names and overlapping CIDRs. This
    way both directions of the "if and only if" are covered often enough.
    """
    aim_valid = draw(st.booleans())
    if aim_valid:
        names = draw(
            st.lists(st.sampled_from(ENV_NAMES), min_size=1, max_size=3, unique=True)
        )
        # /16 blocks disjoint by construction, over an arbitrary range.
        octets = draw(
            st.lists(
                st.integers(min_value=0, max_value=200),
                min_size=len(names),
                max_size=len(names),
                unique=True,
            )
        )
        return [
            draw(_env_spec(name, force_valid=True, cidr=f"10.{octet}.0.0/16"))
            for name, octet in zip(names, octets)
        ]

    names = draw(st.lists(st.sampled_from(ENV_NAMES), min_size=1, max_size=3))
    return [draw(_env_spec(name)) for name in names]


def _cidrs_overlap(configs: list[EnvironmentConfig]) -> bool:
    """Overlap oracle between CIDRs of distinct Environments (Req 1.7)."""
    networks = [ipaddress.ip_network(c.vpc_cidr, strict=True) for c in configs]
    return any(
        left.overlaps(right)
        for index, left in enumerate(networks)
        for right in networks[index + 1 :]
    )


# Feature: aws-devops-infrastructure, Property 1: Configuration validation
# correctness — For every generated Environment configuration (with arbitrary
# values of desired_count, CIDRs and retention days), the IaC validation accepts
# it if and only if it satisfies every rule: the instance counts are integers
# >= 1, the Environment CIDRs are well formed and do not overlap each other, and
# the backup retention is >= 7 days in prod and >= 1 day in the remaining
# Environments. Every invalid configuration is rejected with an error before
# synthesizing, without applying any change.
# Validates: Requirements 1.7, 2.7, 4.3
@settings(max_examples=100, deadline=None)
@given(specs=_env_specs())
def test_validation_accepts_iff_all_rules_hold(
    specs: list[tuple[EnvironmentConfig, bool]],
) -> None:
    configs = [config for config, _ in specs]
    names = [config.env_name for config in configs]

    each_config_valid = all(valid for _, valid in specs)
    names_unique = len(set(names)) == len(names)
    # The overlap is only computable if every CIDR is valid.
    no_overlap = not each_config_valid or not _cidrs_overlap(configs)
    expected_valid = each_config_valid and names_unique and no_overlap

    # Records that both directions of the "if and only if" are exercised.
    event(f"expected set valid: {expected_valid}")

    # Per-Environment rule: validate_config accepts if and only if the
    # Environment satisfies its own rules (overlap is a cross-cutting rule).
    for config, config_valid in specs:
        if config_valid:
            validate_config(config)
        else:
            with pytest.raises(ConfigValidationError):
                validate_config(config)

    # Rules over the set of Environments, including non-overlapping CIDRs.
    snapshot = [dataclasses.asdict(config) for config in configs]
    if expected_valid:
        normalized = validate_environments(configs)
        assert set(normalized) == set(names)
        for config in configs:
            assert normalized[config.env_name].vpc_cidr == config.vpc_cidr
    else:
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_environments(configs)
        # The error identifies the Environment and the invalid parameter.
        assert excinfo.value.env_name in names
        assert excinfo.value.parameter in {
            field.name for field in dataclasses.fields(EnvironmentConfig)
        }

    # Pure fail-fast: the validation applies no change to the input
    # configurations, so the rejection happens before any synthesis.
    assert [dataclasses.asdict(config) for config in configs] == snapshot
