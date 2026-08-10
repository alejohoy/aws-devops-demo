"""Per-Environment configuration model.

Configuration is the only point of variation between Environments:
the same stacks and constructs are instantiated for ``dev`` and ``prod``,
parameterized solely by an :class:`EnvironmentConfig` instance.

The AWS account and region are read from environment variables
(``CDK_DEFAULT_ACCOUNT`` / ``CDK_DEFAULT_REGION``) to keep sensitive account
identifiers out of version control.
"""

import os
from dataclasses import dataclass


@dataclass(frozen=True, kw_only=True)
class EnvironmentConfig:
    """Immutable configuration of an Environment (dev or prod)."""

    # Identity
    env_name: str                    # "dev" | "prod"
    account: str                     # via environment variable, not versioned
    region: str
    project: str = "awsdemo"

    # Networking
    vpc_cidr: str                    # non-overlapping across Environments}
    max_azs: int = 2
    egress_mode: str = "nat"         # "nat" | "endpoints"
    nat_gateways: int = 1            #

    # Backend_API and Frontend
    backend_desired_count: int = 1   # integer >= 1
    frontend_desired_count: int = 1
    task_cpu: int = 256              # minimum Fargate units
    task_memory: int = 512
    health_check_path: str = "/api/health"
    health_check_interval_seconds: int = 30
    health_check_unhealthy_threshold: int = 3

    # Database
    db_instance_class: str = "db.t4g.micro"  # Free Tier in dev
    db_multi_az: bool = False                
    db_backup_retention_days: int = 1        # prod >= 7, others >= 1
    db_deletion_protection: bool = False     # forced to True in prod

    # Authentication
    token_validity_minutes: int = 60         

    # Observability
    log_retention_days: int = 7
    alarm_evaluation_periods: int = 3        
    alb_5xx_threshold: int = 10
    alert_email: str | None = None           # notification channel

    # Public entry point
    domain_name: str | None = None           # e.g. dev.example.com
    hosted_zone_id: str | None = None


def _aws_account() -> str:
    """Read the AWS account from environment variables (not versioned)."""
    return os.environ.get("AWS_ACCOUNT_ID") or os.environ.get("CDK_DEFAULT_ACCOUNT", "")


def _aws_region() -> str:
    """Read the AWS region from environment variables, defaulting to us-east-1."""
    return os.environ.get("AWS_REGION") or os.environ.get("CDK_DEFAULT_REGION", "us-east-1")


def get_dev_config() -> EnvironmentConfig:
    """Default configuration of the dev Environment."""
    return EnvironmentConfig(
        env_name="dev",
        account=_aws_account(),
        region=_aws_region(),
        vpc_cidr="10.0.0.0/16",
        nat_gateways=1,
        backend_desired_count=1,
        db_instance_class="db.t4g.micro",
        db_multi_az=False,
        db_backup_retention_days=1,
        db_deletion_protection=False,
        log_retention_days=7,
    )


def get_prod_config() -> EnvironmentConfig:
    """Default configuration of the prod Environment."""
    return EnvironmentConfig(
        env_name="prod",
        account=_aws_account(),
        region=_aws_region(),
        vpc_cidr="10.1.0.0/16",
        nat_gateways=2,               # one per AZ
        backend_desired_count=2,
        db_instance_class="db.t4g.small",
        db_multi_az=True,
        db_backup_retention_days=7,
        db_deletion_protection=True,  # enforced in prod
        log_retention_days=30,
    )


def get_environments() -> dict[str, EnvironmentConfig]:
    """Every supported Environment, indexed by name."""
    dev = get_dev_config()
    prod = get_prod_config()
    return {dev.env_name: dev, prod.env_name: prod}
