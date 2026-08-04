#!/usr/bin/env python3
"""CDK application entry point (Reqs 6.1, 6.2, 6.4, 6.8, 8.7).

Assembles the entire Infrastructure from a single code base: for every
Environment declared in :mod:`config.environments` it instantiates the same
6 stacks, parameterized only by their ``EnvironmentConfig`` (Req 6.2), with no
duplicated stack or construct code.

Execution order:

1. **Fail-fast validation**: every configuration is normalized and validated
   with :func:`config.validation.validate_environments` BEFORE any stack is
   instantiated. An invalid parameter or overlapping CIDRs across Environments
   abort ``cdk synth``/``cdk deploy`` with a message that identifies the
   Environment, the parameter and the value (Reqs 1.7, 2.7, 4.3).
2. **Per-Environment instantiation** using the ``{project}-{environment}-{domain}``
   naming convention (for example ``awsdemo-dev-network``), which produces
   independent CloudFormation stacks per Environment: an operation on one
   Environment never touches the other's resources (Reqs 6.4, 6.8).
3. **Global tagging** of every resource that supports tags (Req 8.7).

Cross-stack dependencies are resolved by passing construct objects between
stacks of the same ``App``; CloudFormation materializes them as managed
exports/imports and derives the deployment order from them:

``network`` → ``database`` → ``compute`` → ``observability``, with ``repository``
and ``auth`` as additional inputs to ``compute``.

Tagging (Req 8.7): ``ManagedBy`` is applied at the application level, while
``Project`` and ``Environment`` are applied to each Environment's set of
stacks, because their values come from that Environment's configuration and
cannot be single values for the whole application.

The container image tag deployed by the Environment comes from CDK context
(``-c image_tag=<sha>``) or from the ``IMAGE_TAG`` environment variable, so that
the CI_CD_Pipeline deploys the image tagged with the commit SHA (Req 7.7)
without editing the IaC.
"""

import os

from aws_cdk import App, Stack, Tags

from config.environments import EnvironmentConfig, get_environments
from config.validation import validate_environments
from stacks.auth_stack import AuthStack
from stacks.compute_stack import DEFAULT_IMAGE_TAG, ComputeStack
from stacks.database_stack import DatabaseStack
from stacks.network_stack import NetworkStack
from stacks.observability_stack import ObservabilityStack
from stacks.repository_stack import RepositoryStack

#: CDK context key and environment variable holding the tag of the image
#: published by the CI_CD_Pipeline (Req 7.7).
IMAGE_TAG_CONTEXT_KEY = "image_tag"
IMAGE_TAG_ENV_VAR = "IMAGE_TAG"

#: Application-wide tags (Req 8.7).
PROJECT_TAG = "Project"
ENVIRONMENT_TAG = "Environment"
MANAGED_BY_TAG = "ManagedBy"
MANAGED_BY_VALUE = "aws-cdk"

#: Stack domain suffixes, following the ``{project}-{environment}-{domain}``
#: naming convention (Req 6.8).
NETWORK_DOMAIN = "network"
REPOSITORY_DOMAIN = "repository"
AUTH_DOMAIN = "auth"
DATABASE_DOMAIN = "database"
COMPUTE_DOMAIN = "compute"
OBSERVABILITY_DOMAIN = "observability"


def resolve_image_tag(app: App) -> str:
    """Resolve the image tag to deploy (context, environment or default)."""
    from_context = app.node.try_get_context(IMAGE_TAG_CONTEXT_KEY)
    if from_context:
        return str(from_context)
    return os.environ.get(IMAGE_TAG_ENV_VAR) or DEFAULT_IMAGE_TAG


def create_environment_stacks(
    app: App,
    config: EnvironmentConfig,
    *,
    image_tag: str = DEFAULT_IMAGE_TAG,
) -> dict[str, Stack]:
    """Instantiate and tag the 6 stacks of one Environment (Reqs 6.2, 6.8, 8.7).

    Takes an already normalized and validated configuration. Returns the stacks
    indexed by domain so the caller (or the tests) can inspect the assembly
    without building it again.
    """
    prefix = f"{config.project}-{config.env_name}"

    # Networking and isolation: source of the VPC, the subnet selections and
    # the security groups consumed by the remaining stacks (Req 6.3).
    network = NetworkStack(app, f"{prefix}-{NETWORK_DOMAIN}", config=config)

    # Container_Registry of the Environment: ECR repositories for both images.
    repositories = RepositoryStack(app, f"{prefix}-{REPOSITORY_DOMAIN}", config=config)

    # Authentication_Service: User Pool and App Client of the Environment.
    auth = AuthStack(app, f"{prefix}-{AUTH_DOMAIN}", config=config)

    # Persistence: RDS instance in the network's isolated subnets plus the
    # credentials secret in Secrets Manager.
    database = DatabaseStack(
        app,
        f"{prefix}-{DATABASE_DOMAIN}",
        config=config,
        network=network,
    )

    # Compute and public entry point: consumes the VPC and security groups from
    # the network, the ECR repositories, the User Pool identifiers and the
    # database secret.
    compute = ComputeStack(
        app,
        f"{prefix}-{COMPUTE_DOMAIN}",
        config=config,
        network=network,
        repositories=repositories,
        auth=auth,
        database=database,
        image_tag=image_tag,
    )

    # Observability: alarms on the Backend_API target group, the load balancer
    # and the database instance, with notifications over SNS.
    observability = ObservabilityStack(
        app,
        f"{prefix}-{OBSERVABILITY_DOMAIN}",
        config=config,
        compute=compute,
        database=database,
    )

    stacks: dict[str, Stack] = {
        NETWORK_DOMAIN: network,
        REPOSITORY_DOMAIN: repositories,
        AUTH_DOMAIN: auth,
        DATABASE_DOMAIN: database,
        COMPUTE_DOMAIN: compute,
        OBSERVABILITY_DOMAIN: observability,
    }

    # The project identifier and the Environment name come from this
    # Environment's configuration, so they are applied to its stacks rather
    # than to the whole application; both propagate to 100% of the taggable
    # resources (Req 8.7).
    for stack in stacks.values():
        Tags.of(stack).add(PROJECT_TAG, config.project)
        Tags.of(stack).add(ENVIRONMENT_TAG, config.env_name)

    return stacks


def build_app(app: App | None = None) -> App:
    """Build the complete CDK application (all Environments).

    Validates the configuration of every Environment before instantiating the
    first stack: nothing is synthesized when a parameter is invalid.
    """
    app = app or App()

    # Fail-fast: normalization (prod invariants) and cross-Environment CIDR
    # validation before any instantiation (Reqs 1.7, 2.7, 4.3, 4.6).
    environments = validate_environments(get_environments().values())

    # Tag shared by the whole application: every resource is managed by the
    # IaC, never by the AWS console (Reqs 6.1, 8.7).
    Tags.of(app).add(MANAGED_BY_TAG, MANAGED_BY_VALUE)

    image_tag = resolve_image_tag(app)
    for config in environments.values():
        create_environment_stacks(app, config, image_tag=image_tag)

    return app


def main() -> None:
    """Synthesize the CloudFormation templates of every Environment."""
    build_app().synth()


if __name__ == "__main__":
    main()
