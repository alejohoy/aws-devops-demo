"""Container registry stack: per-Environment ECR repositories (Req 7.6).

Each Environment owns its own pair of ECR repositories (``backend-api`` and
``frontend``) where the CI_CD_Pipeline publishes images tagged with the commit
SHA. The repositories enable image scanning on push and a lifecycle policy that
bounds the number of retained images to limit storage cost.

The repositories are exposed as public attributes (``backend_repository`` and
``frontend_repository``) so the compute stack can consume them when building the
container definitions.
"""

from aws_cdk import CfnOutput, Duration, Environment, RemovalPolicy, Stack
from aws_cdk import aws_ecr as ecr
from constructs import Construct

from config.environments import EnvironmentConfig

#: Number of tagged images retained per repository.
MAX_TAGGED_IMAGES = 10

#: Days after which untagged images (orphan layers) expire.
UNTAGGED_IMAGE_EXPIRATION_DAYS = 1

#: Name of the production Environment (images retained after destroy).
PROD_ENV_NAME = "prod"


class RepositoryStack(Stack):
    """Sample_Application ECR repositories for one Environment (Req 7.6)."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: EnvironmentConfig,
        **kwargs,
    ) -> None:
        # {project}-{environment}-{domain} naming convention (Req 6.8).
        kwargs.setdefault("stack_name", f"{config.project}-{config.env_name}-repository")
        kwargs.setdefault(
            "env",
            Environment(account=config.account or None, region=config.region or None),
        )
        kwargs.setdefault(
            "description",
            f"Container registry for Environment {config.env_name} ({config.project})",
        )
        super().__init__(scope, construct_id, **kwargs)

        self.config = config

        # In prod the images are kept after the stack is destroyed so a previous
        # version can be audited or redeployed; in every other Environment they
        # are deleted (contents included) to avoid leaving residual cost
        # (Req 12.6).
        is_prod = config.env_name == PROD_ENV_NAME
        removal_policy = RemovalPolicy.RETAIN if is_prod else RemovalPolicy.DESTROY

        self.backend_repository = self._create_repository(
            construct_id="BackendRepository",
            component="backend-api",
            removal_policy=removal_policy,
            empty_on_delete=not is_prod,
        )
        self.frontend_repository = self._create_repository(
            construct_id="FrontendRepository",
            component="frontend",
            removal_policy=removal_policy,
            empty_on_delete=not is_prod,
        )

        # The URIs are published as outputs so the CI_CD_Pipeline knows where to
        # push each image without hardcoding it (Req 7.7). They contain no
        # sensitive information (Reqs 4.4, 8.2).
        CfnOutput(
            self,
            "BackendRepositoryUri",
            value=self.backend_repository.repository_uri,
            description="Backend_API ECR repository URI",
            export_name=f"{config.project}-{config.env_name}-backend-repository-uri",
        )
        CfnOutput(
            self,
            "FrontendRepositoryUri",
            value=self.frontend_repository.repository_uri,
            description="Frontend ECR repository URI",
            export_name=f"{config.project}-{config.env_name}-frontend-repository-uri",
        )

    def _create_repository(
        self,
        *,
        construct_id: str,
        component: str,
        removal_policy: RemovalPolicy,
        empty_on_delete: bool,
    ) -> ecr.Repository:
        """Create an ECR repository with scan-on-push and lifecycle rules (Req 7.6)."""
        return ecr.Repository(
            self,
            construct_id,
            # {project}/{environment}/{component} naming convention:
            # independent repositories per Environment (Reqs 6.8, 7.6).
            repository_name=f"{self.config.project}/{self.config.env_name}/{component}",
            image_scan_on_push=True,
            # Mutable tags: the CI_CD_Pipeline tags with the commit SHA and must
            # be able to retry publishing the same build without failing
            # (Reqs 7.7, 7.8).
            image_tag_mutability=ecr.TagMutability.MUTABLE,
            # Encryption at rest with AES-256 managed by ECR (the service
            # default, which is why CDK omits it from the template).
            encryption=ecr.RepositoryEncryption.AES_256,
            removal_policy=removal_policy,
            empty_on_delete=empty_on_delete,
            lifecycle_rules=[
                # Untagged images (orphan layers from overwritten builds) expire
                # first.
                ecr.LifecycleRule(
                    rule_priority=1,
                    description="Expire untagged images",
                    tag_status=ecr.TagStatus.UNTAGGED,
                    max_image_age=Duration.days(UNTAGGED_IMAGE_EXPIRATION_DAYS),
                ),
                # The last N tagged images are kept to allow a rollback to the
                # previous tag (procedure of Req 10.7).
                ecr.LifecycleRule(
                    rule_priority=2,
                    description=f"Keep only the latest {MAX_TAGGED_IMAGES} images",
                    tag_status=ecr.TagStatus.ANY,
                    max_image_count=MAX_TAGGED_IMAGES,
                ),
            ],
        )
