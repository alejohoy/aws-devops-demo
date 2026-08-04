# Feature: aws-devops-infrastructure, Property 2: Production invariants after
# normalization — for every input configuration with env_name == "prod", the
# resulting configuration after validation/normalization has Database deletion
# protection enabled and a backup retention >= 7 days, regardless of the input
# values; for every non-production configuration, the input deletion protection
# value is respected.
"""Property 2: production invariants after normalization.

**Validates: Requirements 4.3, 4.6**

The 7-day minimum retention in prod (Req 4.3) is guaranteed by *rejection* in
``validate_config`` (fail-fast), not by a silent adjustment in
``normalize_config``. The property is verified in both directions: a prod
configuration with sufficient retention is accepted and satisfies both
invariants (deletion protection enabled and retention >= 7 days), and one with
insufficient retention is rejected with :class:`ConfigValidationError` before
synthesizing any stack.
"""

from hypothesis import event, given, settings
from hypothesis import strategies as st

import pytest

from config.environments import EnvironmentConfig
from config.validation import (
    PROD_ENV_NAME,
    ConfigValidationError,
    normalize_config,
    validate_config,
)

#: Minimum backup retention required in production (Req 4.3).
PROD_MIN_RETENTION_DAYS = 7


# Environment names: includes "prod" and variants that are NOT prod (including
# case/spacing variants, which must be treated as non-production because the
# Environment name is an exact identifier).
env_names = st.sampled_from([PROD_ENV_NAME, "dev", "staging", "test", "PROD", "prod-eu"])


@st.composite
def env_configs(draw: st.DrawFn) -> EnvironmentConfig:
    """Configurations with arbitrary ``env_name`` and varied relevant fields.

    The fields unrelated to the property (network, compute, health check) are
    kept at valid values so that the only possible reason for rejection is the
    backup retention rules.
    """
    env_name = draw(env_names)
    return EnvironmentConfig(
        env_name=env_name,
        account=draw(st.sampled_from(["", "123456789012"])),
        region="us-east-1",
        vpc_cidr=draw(st.sampled_from(["10.0.0.0/16", "10.1.0.0/16", "172.16.0.0/20"])),
        egress_mode=draw(st.sampled_from(["nat", "endpoints"])),
        nat_gateways=draw(st.integers(min_value=1, max_value=3)),
        backend_desired_count=draw(st.integers(min_value=1, max_value=4)),
        frontend_desired_count=draw(st.integers(min_value=1, max_value=4)),
        # Arbitrary retention, including values below the prod minimum and
        # values that are invalid in any Environment.
        db_backup_retention_days=draw(st.integers(min_value=-5, max_value=35)),
        db_deletion_protection=draw(st.booleans()),
        db_multi_az=draw(st.booleans()),
    )


# Feature: aws-devops-infrastructure, Property 2: Production invariants after normalization
@settings(max_examples=100)
@given(config=env_configs())
def test_property_2_prod_invariants_after_normalization(config: EnvironmentConfig) -> None:
    """Prod satisfies the invariants or is rejected; non-prod keeps its value."""
    original_deletion_protection = config.db_deletion_protection
    original_retention = config.db_backup_retention_days
    is_prod = config.env_name == PROD_ENV_NAME

    normalized = normalize_config(config)

    # Normalization alters neither the Environment nor the declared retention:
    # the minimum retention is guaranteed by rejection, never by a silent
    # adjustment.
    assert normalized.env_name == config.env_name
    assert normalized.db_backup_retention_days == original_retention

    if is_prod:
        # Prod invariant applied by normalization, regardless of the input
        # value (Req 4.6).
        assert normalized.db_deletion_protection is True
    else:
        # Outside prod the input value is respected (Req 4.6).
        assert normalized.db_deletion_protection is original_deletion_protection

    # Rejection oracle: the only parameter that generation can push out of
    # range is the backup retention (Req 4.3).
    retention_minimum = PROD_MIN_RETENTION_DAYS if is_prod else 1
    expected_rejected = original_retention < retention_minimum

    # Records that both directions (acceptance and rejection) are exercised.
    event(f"prod={is_prod}, expected rejection={expected_rejected}")

    if expected_rejected:
        # Fail-fast rejection before synthesizing, identifying the parameter.
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(normalized)
        assert excinfo.value.env_name == normalized.env_name
        assert excinfo.value.parameter == "db_backup_retention_days"
        return

    validate_config(normalized)

    if is_prod:
        # Accepted prod configuration: both invariants hold (Reqs 4.3, 4.6).
        assert normalized.db_deletion_protection is True
        assert normalized.db_backup_retention_days >= PROD_MIN_RETENTION_DAYS
    else:
        # In non-prod the general minimum retention and the input value suffice.
        assert normalized.db_backup_retention_days >= 1
        assert normalized.db_deletion_protection is original_deletion_protection
