"""Unit tests for the fail-fast validation of the per-Environment configuration.

They cover concrete examples of the rules in ``config/validation.py``
(Reqs 1.5, 1.7, 2.6, 2.7, 4.3, 4.6). The universal properties are verified in
``tests/properties/`` (Properties 1 and 2).
"""

import dataclasses

import pytest

from config.environments import (
    EnvironmentConfig,
    get_dev_config,
    get_environments,
    get_prod_config,
)
from config.validation import (
    ConfigValidationError,
    normalize_config,
    validate_config,
    validate_environments,
)


def test_default_environments_are_valid() -> None:
    """The dev and prod defaults pass validation and end up normalized."""
    envs = validate_environments(get_environments().values())

    assert set(envs) == {"dev", "prod"}
    assert envs["prod"].db_deletion_protection is True


def test_normalization_forces_deletion_protection_in_prod() -> None:
    """In prod deletion protection is forced (Req 4.6)."""
    prod = dataclasses.replace(get_prod_config(), db_deletion_protection=False)

    assert normalize_config(prod).db_deletion_protection is True


def test_normalization_respects_non_prod_deletion_protection() -> None:
    """Outside prod the input value is respected (Req 4.6)."""
    dev = get_dev_config()

    assert normalize_config(dev).db_deletion_protection is False
    assert (
        normalize_config(
            dataclasses.replace(dev, db_deletion_protection=True)
        ).db_deletion_protection
        is True
    )


@pytest.mark.parametrize(
    ("parameter", "value"),
    [
        ("backend_desired_count", 0),          # < 1 (Req 2.7)
        ("backend_desired_count", 1.5),        # not an integer (Req 2.7)
        ("frontend_desired_count", -3),
        ("vpc_cidr", "999.0.0.0/16"),          # invalid octet (Req 1.7)
        ("vpc_cidr", "10.0.0.1/16"),           # host bits present
        ("vpc_cidr", "not-a-cidr"),
        ("egress_mode", "vpn"),                # unsupported mode (Req 1.5)
        ("health_check_interval_seconds", 0),  # not positive (Req 2.6)
        ("health_check_unhealthy_threshold", 0),
        ("health_check_path", ""),
    ],
)
def test_invalid_parameter_is_rejected_with_identifying_message(
    parameter: str, value: object
) -> None:
    """The error identifies the Environment, the parameter and the invalid value."""
    config = dataclasses.replace(get_dev_config(), **{parameter: value})

    with pytest.raises(ConfigValidationError) as excinfo:
        validate_config(config)

    message = str(excinfo.value)
    assert parameter in message
    assert repr(value) in message
    assert "dev" in message


def test_nat_egress_requires_at_least_one_gateway() -> None:
    """``egress_mode=nat`` requires at least one NAT gateway (Reqs 1.5, 12.3)."""
    dev = get_dev_config()

    with pytest.raises(ConfigValidationError) as excinfo:
        validate_config(dataclasses.replace(dev, egress_mode="nat", nat_gateways=0))
    assert "nat_gateways" in str(excinfo.value)

    # With endpoints, zero NAT gateways is coherent.
    validate_config(dataclasses.replace(dev, egress_mode="endpoints", nat_gateways=0))


@pytest.mark.parametrize(
    ("env_name", "retention", "is_valid"),
    [
        ("prod", 7, True),
        ("prod", 6, False),
        ("dev", 1, True),
        ("dev", 0, False),
    ],
)
def test_backup_retention_minimum_depends_on_environment(
    env_name: str, retention: int, is_valid: bool
) -> None:
    """Retention >= 7 days in prod and >= 1 elsewhere (Req 4.3)."""
    base = get_prod_config() if env_name == "prod" else get_dev_config()
    config = normalize_config(
        dataclasses.replace(base, db_backup_retention_days=retention)
    )

    if is_valid:
        validate_config(config)
    else:
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(config)
        assert "db_backup_retention_days" in str(excinfo.value)


def test_overlapping_cidrs_between_environments_are_rejected() -> None:
    """The Environment CIDRs cannot overlap each other (Req 1.7)."""
    dev = get_dev_config()
    prod_overlapping = dataclasses.replace(get_prod_config(), vpc_cidr="10.0.128.0/17")

    with pytest.raises(ConfigValidationError) as excinfo:
        validate_environments([dev, prod_overlapping])

    # Literal fragment of the message emitted by ``config/validation.py``.
    assert "overlaps" in str(excinfo.value)


def test_duplicated_environment_name_is_rejected() -> None:
    """Each Environment must have a unique name."""
    dev = get_dev_config()

    with pytest.raises(ConfigValidationError) as excinfo:
        validate_environments([dev, dataclasses.replace(dev, vpc_cidr="10.9.0.0/16")])

    assert "env_name" in str(excinfo.value)


def test_validation_does_not_mutate_input_config() -> None:
    """Validation does not modify the input Environment (pure fail-fast)."""
    prod = dataclasses.replace(get_prod_config(), db_deletion_protection=False)

    normalized = normalize_config(prod)

    assert isinstance(normalized, EnvironmentConfig)
    assert prod.db_deletion_protection is False  # the original does not change
