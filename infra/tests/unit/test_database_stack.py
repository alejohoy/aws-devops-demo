"""Unit assertion tests over the database stack template.

They synthesize ``DatabaseStack`` for the dev and prod Environments and verify
the resulting declarative configuration with ``aws_cdk.assertions``:

- encryption at rest always enabled, whatever the Environment (Req 4.2);
- daily automated backups with the retention parameterized per Environment,
  with >= 7 days in prod and >= 1 day elsewhere (Req 4.3);
- instance size and Multi-AZ taken from the IaC parameters (Req 4.5);
- deletion protection enabled in prod and configurable outside prod (Req 4.6);
- removal policy with a final backup (``Snapshot``) in prod (Req 4.7).
"""

import dataclasses

import pytest
from aws_cdk import App
from aws_cdk.assertions import Match, Template

from config.environments import EnvironmentConfig, get_dev_config, get_prod_config
from config.validation import normalize_config, validate_config
from stacks.database_stack import INSTANCE_CLASS_PREFIX, DatabaseStack
from stacks.network_stack import NetworkStack

RDS_INSTANCE_TYPE = "AWS::RDS::DBInstance"


# ----------------------------------------------------------------------
# Synthesis and template reading helpers
# ----------------------------------------------------------------------
def _synth(config: EnvironmentConfig) -> Template:
    """Synthesizes the database stack of the given Environment."""
    config = normalize_config(config)
    validate_config(config)
    app = App()
    network = NetworkStack(app, f"Network-{config.env_name}", config=config)
    database = DatabaseStack(
        app, f"Database-{config.env_name}", config=config, network=network
    )
    return Template.from_stack(database)


@pytest.fixture(scope="module")
def dev_template() -> Template:
    return _synth(get_dev_config())


@pytest.fixture(scope="module")
def prod_template() -> Template:
    return _synth(get_prod_config())


def _db_instance(template: Template) -> dict:
    """The single RDS instance resource of the template, with its policies."""
    instances = template.find_resources(RDS_INSTANCE_TYPE)
    assert len(instances) == 1, f"a single RDS instance was expected: {list(instances)}"
    return next(iter(instances.values()))


def _properties(template: Template) -> dict:
    return _db_instance(template)["Properties"]


# ----------------------------------------------------------------------
# Req 4.2: encryption at rest
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_storage_is_encrypted_at_rest(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """Encryption at rest is enabled in every Environment (Req 4.2)."""
    template = dev_template if env_name == "dev" else prod_template

    assert _properties(template)["StorageEncrypted"] is True


def test_encryption_is_not_configurable_per_environment() -> None:
    """Encryption does not depend on the Environment configuration (Req 4.2)."""
    # A non-prod Environment with the most austere configuration is still encrypted.
    config = dataclasses.replace(
        get_dev_config(), db_multi_az=False, db_backup_retention_days=1
    )

    _synth(config).has_resource_properties(
        RDS_INSTANCE_TYPE, Match.object_like({"StorageEncrypted": True})
    )


# ----------------------------------------------------------------------
# Req 4.3: daily automated backups with retention per Environment
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("env_name", "expected_retention"), [("dev", 1), ("prod", 7)]
)
def test_backup_retention_comes_from_environment_configuration(
    env_name: str,
    expected_retention: int,
    dev_template: Template,
    prod_template: Template,
) -> None:
    """The backup retention is the one declared per Environment (Req 4.3)."""
    template = dev_template if env_name == "dev" else prod_template
    config = get_dev_config() if env_name == "dev" else get_prod_config()

    properties = _properties(template)

    assert properties["BackupRetentionPeriod"] == config.db_backup_retention_days
    assert properties["BackupRetentionPeriod"] == expected_retention
    # Retention >= 1 day implies daily automated backups are enabled.
    assert properties["BackupRetentionPeriod"] >= 1


def test_custom_backup_retention_is_reflected_in_the_template() -> None:
    """Changing the retention in the configuration changes the template (Req 4.3)."""
    config = dataclasses.replace(get_dev_config(), db_backup_retention_days=14)

    assert _properties(_synth(config))["BackupRetentionPeriod"] == 14


def test_production_backups_survive_instance_deletion(
    dev_template: Template, prod_template: Template
) -> None:
    """In prod automated backups are not deleted with the instance (Req 4.3)."""
    assert _properties(prod_template)["DeleteAutomatedBackups"] is False
    # Outside prod no residual backup cost is left behind (Req 12.6).
    assert _properties(dev_template)["DeleteAutomatedBackups"] is True


# ----------------------------------------------------------------------
# Req 4.5: parameterized instance size and Multi-AZ
# ----------------------------------------------------------------------
@pytest.mark.parametrize(("env_name", "expected_multi_az"), [("dev", False), ("prod", True)])
def test_multi_az_comes_from_environment_configuration(
    env_name: str,
    expected_multi_az: bool,
    dev_template: Template,
    prod_template: Template,
) -> None:
    """Multi-AZ high availability is an IaC parameter (Req 4.5)."""
    template = dev_template if env_name == "dev" else prod_template
    config = get_dev_config() if env_name == "dev" else get_prod_config()

    assert _properties(template)["MultiAZ"] is config.db_multi_az
    assert _properties(template)["MultiAZ"] is expected_multi_az


@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_instance_class_comes_from_environment_configuration(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """The instance size is taken from the Environment configuration (Req 4.5)."""
    template = dev_template if env_name == "dev" else prod_template
    config = get_dev_config() if env_name == "dev" else get_prod_config()

    expected = config.db_instance_class
    if not expected.startswith(INSTANCE_CLASS_PREFIX):
        expected = f"{INSTANCE_CLASS_PREFIX}{expected}"

    assert _properties(template)["DBInstanceClass"] == expected


def test_multi_az_can_be_enabled_outside_production() -> None:
    """Multi-AZ is configurable in any Environment, not only in prod (Req 4.5)."""
    config = dataclasses.replace(
        get_dev_config(), db_multi_az=True, db_instance_class="db.t4g.small"
    )

    properties = _properties(_synth(config))

    assert properties["MultiAZ"] is True
    assert properties["DBInstanceClass"] == "db.t4g.small"


# ----------------------------------------------------------------------
# Req 4.6: deletion protection
# ----------------------------------------------------------------------
def test_production_enables_deletion_protection(prod_template: Template) -> None:
    """prod enables deletion protection (Req 4.6)."""
    assert _properties(prod_template)["DeletionProtection"] is True


def test_production_deletion_protection_cannot_be_disabled_by_configuration() -> None:
    """Even if the configuration disables it, prod forces it to True (Req 4.6)."""
    config = dataclasses.replace(get_prod_config(), db_deletion_protection=False)

    assert _properties(_synth(config))["DeletionProtection"] is True


@pytest.mark.parametrize("deletion_protection", [False, True])
def test_deletion_protection_is_configurable_outside_production(
    deletion_protection: bool,
) -> None:
    """Outside prod the protection is decided by the IaC parameter (Req 4.6)."""
    config = dataclasses.replace(
        get_dev_config(), db_deletion_protection=deletion_protection
    )

    assert _properties(_synth(config))["DeletionProtection"] is deletion_protection


# ----------------------------------------------------------------------
# Req 4.7: final backup when destroying production
# ----------------------------------------------------------------------
def test_production_removal_policy_takes_a_final_snapshot(
    prod_template: Template,
) -> None:
    """Destroying prod produces a final backup before deleting (Req 4.7)."""
    instance = _db_instance(prod_template)

    assert instance["DeletionPolicy"] == "Snapshot"
    assert instance["UpdateReplacePolicy"] == "Snapshot"


def test_non_production_removal_policy_destroys_the_instance(
    dev_template: Template,
) -> None:
    """Outside prod the instance is deleted with no residual cost (Req 12.6)."""
    instance = _db_instance(dev_template)

    assert instance["DeletionPolicy"] == "Delete"
    assert instance["UpdateReplacePolicy"] == "Delete"
