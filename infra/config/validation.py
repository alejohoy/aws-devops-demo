"""Fail-fast validation of the per-Environment configuration.

This module validates and normalizes
:class:`~config.environments.EnvironmentConfig` instances BEFORE any CDK stack
is instantiated (Reqs 1.5, 1.7, 2.6, 2.7, 4.3, 4.6). An invalid parameter
raises :class:`ConfigValidationError` with a message identifying the
Environment, the parameter and the invalid value, so that ``cdk synth``/
``cdk deploy`` fail without applying any change.

Rules enforced (see design.md):

- ``backend_desired_count`` and ``frontend_desired_count`` integers >= 1 (Reqs 2.5, 2.7)
- Well-formed CIDRs that do not overlap across Environments (Req 1.7)
- ``db_backup_retention_days`` >= 7 in prod, >= 1 elsewhere (Req 4.3)
- ``egress_mode`` in {"nat", "endpoints"}; ``nat_gateways`` >= 0, and >= 1
  when ``egress_mode == "nat"`` (Reqs 1.5, 12.3)
- Positive health check parameters (Req 2.6)
- Normalization: ``env_name == "prod"`` forces ``db_deletion_protection = True`` (Req 4.6)
"""

import ipaddress
from collections.abc import Iterable
from dataclasses import replace

from config.environments import EnvironmentConfig

#: Name of the production Environment (invariants of Reqs 4.3 and 4.6).
PROD_ENV_NAME = "prod"

#: Supported internet egress modes (Req 1.5).
VALID_EGRESS_MODES = frozenset({"nat", "endpoints"})


class ConfigValidationError(ValueError):
    """Invalid Environment configuration detected before synthesis."""

    def __init__(self, env_name: str, parameter: str, value: object, reason: str):
        self.env_name = env_name
        self.parameter = parameter
        self.value = value
        self.reason = reason
        super().__init__(
            f"Invalid configuration in Environment '{env_name}': "
            f"parameter '{parameter}' with value {value!r} {reason}."
        )


def _require_int(config: EnvironmentConfig, parameter: str, minimum: int) -> None:
    """Require ``parameter`` to be an integer (not bool) >= ``minimum``."""
    value = getattr(config, parameter)
    # bool is a subclass of int; it is rejected explicitly (Req 2.7: "is not an integer").
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigValidationError(
            config.env_name, parameter, value, "is not an integer"
        )
    if value < minimum:
        raise ConfigValidationError(
            config.env_name, parameter, value, f"is below the allowed minimum ({minimum})"
        )


def _parse_cidr(config: EnvironmentConfig) -> ipaddress.IPv4Network:
    """Validate that ``vpc_cidr`` is a well-formed IPv4 CIDR block (Req 1.7)."""
    value = config.vpc_cidr
    if not isinstance(value, str):
        raise ConfigValidationError(
            config.env_name, "vpc_cidr", value, "is not a CIDR-formatted string"
        )
    try:
        network = ipaddress.ip_network(value, strict=True)
    except ValueError as exc:
        raise ConfigValidationError(
            config.env_name, "vpc_cidr", value, f"is not a valid CIDR block ({exc})"
        ) from exc
    if not isinstance(network, ipaddress.IPv4Network):
        raise ConfigValidationError(
            config.env_name, "vpc_cidr", value, "must be an IPv4 CIDR block"
        )
    return network


def normalize_config(config: EnvironmentConfig) -> EnvironmentConfig:
    """Normalize a configuration by applying the production invariants.

    In prod, ``db_deletion_protection = True`` is enforced regardless of the
    input value (Req 4.6); in every other Environment the input value is kept
    as provided.
    """
    if config.env_name == PROD_ENV_NAME and config.db_deletion_protection is not True:
        return replace(config, db_deletion_protection=True)
    return config


def validate_config(config: EnvironmentConfig) -> None:
    """Validate the parameters of a single Environment (no cross-Environment rules).

    Raises :class:`ConfigValidationError` on the first invalid parameter. It
    instantiates no stack and does not modify the Environment.
    """
    # Instance counts: integers >= 1 (Reqs 2.5, 2.7)
    _require_int(config, "backend_desired_count", minimum=1)
    _require_int(config, "frontend_desired_count", minimum=1)

    # Well-formed CIDR (Req 1.7); overlap is validated across Environments.
    _parse_cidr(config)

    # Backup retention: >= 7 in prod, >= 1 elsewhere (Req 4.3)
    retention_min = 7 if config.env_name == PROD_ENV_NAME else 1
    _require_int(config, "db_backup_retention_days", minimum=retention_min)

    # Internet egress (Reqs 1.5, 12.3)
    if config.egress_mode not in VALID_EGRESS_MODES:
        raise ConfigValidationError(
            config.env_name,
            "egress_mode",
            config.egress_mode,
            f"is not a supported egress mode (allowed: {sorted(VALID_EGRESS_MODES)})",
        )
    nat_minimum = 1 if config.egress_mode == "nat" else 0
    _require_int(config, "nat_gateways", minimum=nat_minimum)

    # Backend_API health check: positive parameters (Req 2.6)
    _require_int(config, "health_check_interval_seconds", minimum=1)
    _require_int(config, "health_check_unhealthy_threshold", minimum=1)
    if not config.health_check_path or not isinstance(config.health_check_path, str):
        raise ConfigValidationError(
            config.env_name,
            "health_check_path",
            config.health_check_path,
            "must be a non-empty path",
        )


def validate_environments(
    configs: Iterable[EnvironmentConfig],
) -> dict[str, EnvironmentConfig]:
    """Normalize and validate every Environment before any synthesis.

    Applies the production normalization, validates each Environment
    individually and checks that CIDRs do not overlap across Environments
    (Req 1.7). Returns the normalized configurations indexed by Environment
    name, ready to instantiate the stacks.
    """
    normalized: dict[str, EnvironmentConfig] = {}
    networks: dict[str, ipaddress.IPv4Network] = {}

    for config in configs:
        config = normalize_config(config)
        validate_config(config)

        if config.env_name in normalized:
            raise ConfigValidationError(
                config.env_name,
                "env_name",
                config.env_name,
                "is duplicated: each Environment must have a unique name",
            )

        network = _parse_cidr(config)
        for other_env, other_network in networks.items():
            if network.overlaps(other_network):
                raise ConfigValidationError(
                    config.env_name,
                    "vpc_cidr",
                    config.vpc_cidr,
                    f"overlaps with CIDR {other_network} of Environment '{other_env}'",
                )

        normalized[config.env_name] = config
        networks[config.env_name] = network

    return normalized
