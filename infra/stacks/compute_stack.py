"""Compute and public entry point stack (Reqs 2, 3).

Provisions the Environment's Amazon ECS cluster, the application load balancer
(ALB) in the public subnets and the two Fargate services of the
Sample_Application, by instantiating the reusable
:class:`~app_constructs.ecs_web_service.EcsWebService` construct twice (Req 6.3):

- **Frontend**: port 3000, default route of the load balancer (Reqs 3.1, 3.4).
- **Backend_API**: port 8080, ``/api/*`` route (Reqs 2.1, 3.3).

Both images are pulled from the ECR repositories of the same Environment
(Reqs 2.1, 7.6), tagged with the build identifier published by the
CI_CD_Pipeline (Req 7.7).

Public entry point and TLS:

- HTTP :80 listener that answers with a 301 redirect to the HTTPS equivalent
  (Reqs 3.5, 8.5).
- HTTPS :443 listener with an ACM certificate validated by DNS over the Route 53
  hosted zone of the domain parameterized per Environment, and a TLS 1.2 or
  higher security policy (Reqs 3.2, 8.4).
- A/AAAA records for the Environment's domain pointing at the load balancer.

If the Environment has no domain configured yet (``domain_name``), no valid
certificate can be issued: the stack synthesizes only the HTTP listener towards
the Frontend and emits a synthesis warning naming the missing parameter, so the
Environment remains deployable for testing while the absence of HTTPS stays
explicit.

Configuration delivery (never a value in the template, Reqs 2.2, 8.2, 13.3):

- The stack creates the Environment's Parameter_Store parameters with the
  :class:`~app_constructs.environment_parameters.EnvironmentParameters`
  construct, under ``/{project}/{environment}/`` (Req 13.1). The parameters and
  the task definitions that reference them live in this same stack, so the
  reference by ARN always resolves inside one template and no cross-stack export
  is needed.
- Both containers receive that configuration through the ``secrets`` field with
  ``ecs.Secret.from_ssm_parameter``: only the parameter ARN reaches the
  template, and the ECS agent resolves the value at task start and hands it to
  the container as a plain environment variable (Reqs 2.3, 3.3, 13.3). An
  Operator can therefore change a value and apply it by restarting the tasks,
  with no IaC deployment (Req 13.6).
- The Backend_API additionally receives the Database credentials by secret ARN
  from Secrets_Manager, which is where every secret stays (Reqs 2.2, 4.4).
- The ``environment`` field keeps only the structural values: ``ENVIRONMENT``,
  ``PORT`` (Frontend) and ``DB_SECRET_NAME`` (Backend_API).
- The task role of each service gets a single ``ssm:GetParameter*`` statement
  scoped to this Environment's parameter ARN pattern, so no task role can read
  another Environment's path (Reqs 8.1, 8.2, 13.5).

Synthesis stays free of AWS calls: parameters are **created** and referenced by
ARN, never read with ``value_from_lookup`` or ``value_for_string_parameter``
(Req 13.4).
"""

from aws_cdk import Annotations, CfnOutput, Environment, Stack
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_route53_targets as route53_targets
from constructs import Construct

from app_constructs.ecs_web_service import EcsWebService
from app_constructs.environment_parameters import EnvironmentParameters
from config.environments import EnvironmentConfig
from stacks.auth_stack import AuthStack
from stacks.database_stack import DatabaseStack
from stacks.network_stack import (
    BACKEND_PORT,
    FRONTEND_PORT,
    HTTP_PORT,
    HTTPS_PORT,
    NetworkStack,
)
from stacks.repository_stack import RepositoryStack

#: Component names used in resources, logs and target groups.
FRONTEND_COMPONENT = "frontend"
BACKEND_COMPONENT = "backend-api"

#: Backend_API path behind the load balancer; everything else goes to the Frontend.
BACKEND_PATH_PATTERN = "/api/*"

#: Priority of the Backend_API routing rule (lower = evaluated earlier).
BACKEND_RULE_PRIORITY = 10

#: Frontend health check path (SSR of the home page).
FRONTEND_HEALTH_CHECK_PATH = "/"

#: Security policy of the HTTPS listener: rejects TLS older than 1.2
#: (Reqs 3.2, 8.4).
TLS_SSL_POLICY = elbv2.SslPolicy.RECOMMENDED_TLS

#: Status code of the permanent HTTP to HTTPS redirect (Reqs 3.5, 8.5).
HTTP_TO_HTTPS_REDIRECT_STATUS = "HTTP_301"

#: Image tag used when the CI_CD_Pipeline does not provide the commit SHA.
DEFAULT_IMAGE_TAG = "latest"

#: Actions the task role needs to read the Environment's configuration from
#: Parameter_Store. ``GetParameter``/``GetParameters`` cover a read by name and
#: ``GetParametersByPath`` a read of the whole Environment prefix; every one of
#: them is scoped to that prefix and to nothing else (Reqs 8.1, 13.5).
PARAMETER_STORE_READ_ACTIONS = (
    "ssm:GetParameter",
    "ssm:GetParameters",
    "ssm:GetParametersByPath",
)

#: Minimum number of labels in a domain to infer its hosted zone.
_MIN_LABELS_WITH_SUBDOMAIN = 3


def hosted_zone_name(domain_name: str) -> str:
    """Infer the name of the hosted zone that contains ``domain_name``.

    For ``dev.example.com`` the zone is ``example.com``; for a second-level
    domain (``example.com``) the zone is the domain itself.
    """
    labels = domain_name.strip(".").split(".")
    if len(labels) >= _MIN_LABELS_WITH_SUBDOMAIN:
        return ".".join(labels[1:])
    return ".".join(labels)


class ComputeStack(Stack):
    """ECS cluster, load balancer and Fargate services of the Environment.

    Exposes ``cluster``, ``load_balancer``, ``https_listener`` (or ``None``),
    ``frontend``, ``backend``, ``public_url`` and ``parameters`` (the
    Environment's Parameter_Store configuration) as public attributes so the
    observability stack can create alarms on the Backend_API target group and on
    the load balancer (Reqs 9.3, 9.5).
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: EnvironmentConfig,
        network: NetworkStack,
        repositories: RepositoryStack,
        auth: AuthStack,
        database: DatabaseStack,
        image_tag: str = DEFAULT_IMAGE_TAG,
        **kwargs,
    ) -> None:
        # {project}-{environment}-{domain} naming convention, with an
        # independent stack per Environment (Req 6.8).
        kwargs.setdefault("stack_name", f"{config.project}-{config.env_name}-compute")
        kwargs.setdefault(
            "env",
            Environment(account=config.account or None, region=config.region or None),
        )
        kwargs.setdefault(
            "description",
            f"Compute and public entry point for Environment {config.env_name} ({config.project})",
        )
        super().__init__(scope, construct_id, **kwargs)

        self.config = config
        self.network = network
        self.image_tag = image_tag

        self.cluster = ecs.Cluster(
            self,
            "Cluster",
            cluster_name=f"{config.project}-{config.env_name}",
            vpc=network.vpc,
            # Service CPU and memory metrics are available without Container
            # Insights, which is billed separately (Reqs 9.2, 12.3).
            container_insights_v2=ecs.ContainerInsights.DISABLED,
        )

        # Load balancer in the public subnets: the only component directly
        # exposed to the internet (Reqs 1.6, 3.2).
        self.load_balancer = elbv2.ApplicationLoadBalancer(
            self,
            "LoadBalancer",
            load_balancer_name=f"{config.project}-{config.env_name}-alb",
            vpc=network.vpc,
            vpc_subnets=network.public_subnets,
            security_group=network.alb_security_group,
            internet_facing=True,
            drop_invalid_header_fields=True,
        )

        self.hosted_zone = self._lookup_hosted_zone()
        self.certificate = self._create_certificate()

        # Public URL of the Environment: the domain over HTTPS when there is a
        # certificate and, failing that, the load balancer DNS name over HTTP.
        if config.domain_name and self.certificate is not None:
            self.public_url = f"https://{config.domain_name}"
        else:
            self.public_url = f"http://{self.load_balancer.load_balancer_dns_name}"

        # Non-sensitive per-Environment configuration in Parameter_Store, under
        # /{project}/{environment}/ (Req 13.1). It is created here, after
        # ``public_url`` is known and before the services that reference it: the
        # parameters and the task definitions live in the same stack, so no
        # cross-stack export is involved. Every value comes from this
        # Environment's declaration or from a construct object of the same
        # Environment, so synthesis reads nothing from AWS (Req 13.4).
        self.parameters = EnvironmentParameters(
            self,
            "EnvironmentParameters",
            config=config,
            backend_api_url=self.public_url,
            cognito_user_pool_id=auth.user_pool_id,
            cognito_client_id=auth.user_pool_client_id,
        )

        # Fargate services: the same construct instantiated per component
        # (Req 6.3), with the images from the Environment's ECR repositories
        # (Reqs 2.1, 7.6).
        self.backend = self._create_backend_service(repositories, database)
        self.frontend = self._create_frontend_service(repositories)

        self.https_listener = self._create_https_listener()
        self.http_listener = self._create_http_listener()

        self._create_dns_records()

        CfnOutput(
            self,
            "LoadBalancerDnsName",
            value=self.load_balancer.load_balancer_dns_name,
            description="DNS name of the Environment's load balancer",
        )
        CfnOutput(
            self,
            "PublicUrl",
            value=self.public_url,
            description="Public entry point of the Environment",
            export_name=f"{config.project}-{config.env_name}-public-url",
        )

    # ------------------------------------------------------------------
    # TLS and DNS
    # ------------------------------------------------------------------
    def _lookup_hosted_zone(self) -> route53.IHostedZone | None:
        """Reference the Route 53 hosted zone of the Environment's domain.

        It is resolved by attributes (without ``lookup``) so synthesis needs
        neither AWS credentials nor access to the account.
        """
        if not (self.config.domain_name and self.config.hosted_zone_id):
            return None

        return route53.HostedZone.from_hosted_zone_attributes(
            self,
            "HostedZone",
            hosted_zone_id=self.config.hosted_zone_id,
            zone_name=hosted_zone_name(self.config.domain_name),
        )

    def _create_certificate(self) -> acm.ICertificate | None:
        """Issue the ACM certificate for the Environment's domain (Req 3.2).

        Validation is done by DNS over the Route 53 hosted zone when the
        Environment declares ``hosted_zone_id``: in that case CDK creates the
        validation records. With no domain configured no certificate is issued
        and the Environment is left without HTTPS, which is warned about during
        synthesis.
        """
        if not self.config.domain_name:
            Annotations.of(self).add_warning(
                f"Environment '{self.config.env_name}' does not define "
                "'domain_name': no ACM certificate is issued and the public "
                "entry point is exposed over HTTP only. Set 'domain_name' and "
                "'hosted_zone_id' to enable HTTPS (Reqs 3.2, 8.4)."
            )
            return None

        validation = (
            acm.CertificateValidation.from_dns(self.hosted_zone)
            if self.hosted_zone is not None
            else acm.CertificateValidation.from_dns()
        )

        return acm.Certificate(
            self,
            "Certificate",
            domain_name=self.config.domain_name,
            validation=validation,
        )

    def _create_dns_records(self) -> None:
        """Point the Environment's domain at the load balancer (Req 3.2)."""
        if self.hosted_zone is None or not self.config.domain_name:
            return

        target = route53.RecordTarget.from_alias(
            route53_targets.LoadBalancerTarget(self.load_balancer)
        )
        route53.ARecord(
            self,
            "AliasRecord",
            zone=self.hosted_zone,
            record_name=self.config.domain_name,
            target=target,
        )
        route53.AaaaRecord(
            self,
            "AliasRecordIpv6",
            zone=self.hosted_zone,
            record_name=self.config.domain_name,
            target=target,
        )

    # ------------------------------------------------------------------
    # Fargate services
    # ------------------------------------------------------------------
    def _parameter_store_statement(self) -> iam.PolicyStatement:
        """Allow a task role to read only this Environment's parameters.

        A single statement scoped to
        ``arn:{partition}:ssm:{region}:{account}:parameter/{project}/{environment}/*``:
        it matches every parameter of this Environment and no parameter of
        another one, so no task role can read a foreign Environment's
        configuration (Reqs 8.1, 8.2, 13.5). The ``grant_read`` CDK performs for
        each ``secrets`` entry covers the *execution* role, which is a different
        identity; this statement is what a container would need if it ever read a
        parameter itself.
        """
        return iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=list(PARAMETER_STORE_READ_ACTIONS),
            resources=[self.parameters.parameter_arn_pattern],
        )

    def _create_backend_service(
        self,
        repositories: RepositoryStack,
        database: DatabaseStack,
    ) -> EcsWebService:
        """Instantiate the Backend_API (port 8080, ``/api/*`` route)."""
        secret = database.secret
        parameters = self.parameters.parameters

        return EcsWebService(
            self,
            "BackendService",
            config=self.config,
            component=BACKEND_COMPONENT,
            cluster=self.cluster,
            # Image published by the CI_CD_Pipeline in this Environment's ECR
            # repository (Reqs 2.1, 7.6, 7.7).
            image=ecs.ContainerImage.from_ecr_repository(
                repositories.backend_repository, self.image_tag
            ),
            container_port=BACKEND_PORT,
            desired_count=self.config.backend_desired_count,
            security_group=self.network.backend_security_group,
            vpc_subnets=self.network.app_subnets,
            health_check_path=self.config.health_check_path,
            environment={
                # Structural values only: they stay literal in the template
                # because they are not Operator-tunable configuration
                # (Reqs 13.3, 13.6).
                "ENVIRONMENT": self.config.env_name,
                # Name (not value) of the secret, so the fail-fast startup can
                # identify it in its logs (Req 8.3).
                "DB_SECRET_NAME": secret.secret_name,
            },
            secrets={
                # Database credentials resolved at runtime from the secret ARN:
                # their value never appears in the template or in the service
                # definition (Reqs 2.2, 4.4, 8.2).
                "DB_HOST": ecs.Secret.from_secrets_manager(secret, "host"),
                "DB_PORT": ecs.Secret.from_secrets_manager(secret, "port"),
                "DB_NAME": ecs.Secret.from_secrets_manager(secret, "dbname"),
                "DB_USER": ecs.Secret.from_secrets_manager(secret, "username"),
                "DB_PASSWORD": ecs.Secret.from_secrets_manager(secret, "password"),
                # Identifiers of the Authentication_Service and the region of
                # the same Environment, referenced by parameter ARN: the ECS
                # agent resolves them at task start and the Backend_API reads
                # them as ordinary environment variables (Reqs 2.3, 13.3).
                "COGNITO_USER_POOL_ID": ecs.Secret.from_ssm_parameter(
                    parameters["COGNITO_USER_POOL_ID"]
                ),
                "COGNITO_CLIENT_ID": ecs.Secret.from_ssm_parameter(
                    parameters["COGNITO_CLIENT_ID"]
                ),
                "AWS_REGION": ecs.Secret.from_ssm_parameter(parameters["AWS_REGION"]),
            },
            # Read access bounded to this Environment's parameter path
            # (Reqs 8.1, 13.5).
            task_role_statements=[self._parameter_store_statement()],
        )

    def _create_frontend_service(
        self,
        repositories: RepositoryStack,
    ) -> EcsWebService:
        """Instantiate the Frontend (port 3000, default route)."""
        parameters = self.parameters.parameters

        return EcsWebService(
            self,
            "FrontendService",
            config=self.config,
            component=FRONTEND_COMPONENT,
            cluster=self.cluster,
            image=ecs.ContainerImage.from_ecr_repository(
                repositories.frontend_repository, self.image_tag
            ),
            container_port=FRONTEND_PORT,
            desired_count=self.config.frontend_desired_count,
            security_group=self.network.frontend_security_group,
            vpc_subnets=self.network.app_subnets,
            # SSR of the home page is the Frontend's health check: if it stops
            # responding, the ALB routes no traffic to the task (Req 3.6).
            health_check_path=FRONTEND_HEALTH_CHECK_PATH,
            environment={
                # Structural values only: the Environment identity and the
                # listening port, which must match the port mapping and the
                # target group and therefore cannot change at runtime
                # (Reqs 13.3, 13.6).
                "ENVIRONMENT": self.config.env_name,
                "PORT": str(FRONTEND_PORT),
            },
            secrets={
                # Per-Environment configuration referenced by parameter ARN and
                # resolved by the ECS agent at task start; the Frontend reads it
                # as plain environment variables, with no values hardcoded in
                # its code and no AWS API call (Reqs 3.3, 3.4, 13.3, 13.7).
                "BACKEND_API_URL": ecs.Secret.from_ssm_parameter(
                    parameters["BACKEND_API_URL"]
                ),
                "COGNITO_USER_POOL_ID": ecs.Secret.from_ssm_parameter(
                    parameters["COGNITO_USER_POOL_ID"]
                ),
                "COGNITO_CLIENT_ID": ecs.Secret.from_ssm_parameter(
                    parameters["COGNITO_CLIENT_ID"]
                ),
                "AWS_REGION": ecs.Secret.from_ssm_parameter(parameters["AWS_REGION"]),
            },
            # Read access bounded to this Environment's parameter path
            # (Reqs 8.1, 13.5).
            task_role_statements=[self._parameter_store_statement()],
        )

    # ------------------------------------------------------------------
    # Listeners and routing
    # ------------------------------------------------------------------
    def _create_https_listener(self) -> elbv2.ApplicationListener | None:
        """Create the HTTPS :443 listener with TLS 1.2+ (Reqs 3.2, 8.4)."""
        if self.certificate is None:
            return None

        listener = self.load_balancer.add_listener(
            "HttpsListener",
            port=HTTPS_PORT,
            protocol=elbv2.ApplicationProtocol.HTTPS,
            certificates=[self.certificate],
            ssl_policy=TLS_SSL_POLICY,
            open=False,
            # All remaining traffic is served by the Frontend with SSR (Req 3.1).
            default_target_groups=[self.frontend.target_group],
        )
        self._add_backend_rule(listener)
        return listener

    def _create_http_listener(self) -> elbv2.ApplicationListener:
        """Create the HTTP :80 listener.

        With HTTPS available it answers with a 301 redirect to the encrypted
        equivalent (Reqs 3.5, 8.5). With no domain configured there is no HTTPS
        target to redirect to, so it serves the application directly (the
        synthesis warning already flags the absence of TLS).
        """
        if self.https_listener is not None:
            return self.load_balancer.add_listener(
                "HttpListener",
                port=HTTP_PORT,
                protocol=elbv2.ApplicationProtocol.HTTP,
                open=False,
                default_action=elbv2.ListenerAction.redirect(
                    protocol="HTTPS",
                    port=str(HTTPS_PORT),
                    permanent=True,
                ),
            )

        listener = self.load_balancer.add_listener(
            "HttpListener",
            port=HTTP_PORT,
            protocol=elbv2.ApplicationProtocol.HTTP,
            open=False,
            default_target_groups=[self.frontend.target_group],
        )
        self._add_backend_rule(listener)
        return listener

    def _add_backend_rule(self, listener: elbv2.ApplicationListener) -> None:
        """Route ``/api/*`` to the Backend_API on the given listener (Req 2.1)."""
        listener.add_target_groups(
            "BackendRule",
            priority=BACKEND_RULE_PRIORITY,
            conditions=[elbv2.ListenerCondition.path_patterns([BACKEND_PATH_PATTERN])],
            target_groups=[self.backend.target_group],
        )
