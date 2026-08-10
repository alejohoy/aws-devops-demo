"""Networking and isolation stack.

Provisions an independent VPC per Environment with three subnet tiers
across at least 2 availability zones:

- ``public``: only components directly exposed to the internet (the ALB and, in
  ``nat`` mode, the NAT gateways).
- ``app``: Frontend and Backend_API ECS tasks, without public IPs.
- ``data``: the Database, with no inbound or outbound internet route.

Internet egress from the private subnets is selectable through the Environment
configuration (``egress_mode``):

- ``nat``: N NAT gateways in the public subnets (count parameterized).
- ``endpoints``: no NAT; interface VPC endpoints (ECR api/dkr, CloudWatch Logs,
  Secrets Manager) plus the S3 gateway endpoint.

Security groups deny all ingress by default, and rules between internal
components reference security groups instead of open IP ranges. The
only group with ingress from the internet is the load balancer's, on the HTTP
and HTTPS ports.
"""

from aws_cdk import Environment, Stack
from aws_cdk import aws_ec2 as ec2
from constructs import Construct

from config.environments import EnvironmentConfig

#: Component ports.
HTTP_PORT = 80
HTTPS_PORT = 443
FRONTEND_PORT = 3000
BACKEND_PORT = 8080
DATABASE_PORT = 5432

#: Subnet group names, stable across egress modes.
PUBLIC_SUBNET_GROUP = "public"
APP_SUBNET_GROUP = "app"
DATA_SUBNET_GROUP = "data"

#: NAT-less egress mode, based on VPC endpoints.
EGRESS_MODE_ENDPOINTS = "endpoints"


class NetworkStack(Stack):
    """VPC, subnets, egress mechanism and security groups of the Environment.

    Exposes the VPC, the subnet selections and the four security groups as
    public attributes, so the database and compute stacks consume them without
    duplicating configuration.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: EnvironmentConfig,
        **kwargs,
    ) -> None:
        kwargs.setdefault("stack_name", f"{config.project}-{config.env_name}-network")
        kwargs.setdefault(
            "env",
            Environment(account=config.account or None, region=config.region or None),
        )
        kwargs.setdefault(
            "description",
            f"Networking and isolation for Environment {config.env_name} ({config.project})",
        )
        super().__init__(scope, construct_id, **kwargs)

        self.config = config
        self.uses_nat_egress = config.egress_mode != EGRESS_MODE_ENDPOINTS

        self.vpc = self._create_vpc()

        # Subnet selections reused by the remaining stacks.
        self.public_subnets = ec2.SubnetSelection(subnet_group_name=PUBLIC_SUBNET_GROUP)
        self.app_subnets = ec2.SubnetSelection(subnet_group_name=APP_SUBNET_GROUP)
        self.data_subnets = ec2.SubnetSelection(subnet_group_name=DATA_SUBNET_GROUP)

        (
            self.alb_security_group,
            self.frontend_security_group,
            self.backend_security_group,
            self.database_security_group,
        ) = self._create_security_groups()

        if not self.uses_nat_egress:
            self.endpoints_security_group = self._create_vpc_endpoints()
        else:
            self.endpoints_security_group = None

    # ------------------------------------------------------------------
    # VPC and subnets
    # ------------------------------------------------------------------
    def _create_vpc(self) -> ec2.Vpc:
        """Create the Environment's VPC with its three subnet tiers.

        In ``endpoints`` mode the application tier is provisioned as isolated
        subnets (no NAT, no internet route): the required egress is served by
        VPC endpoints.
        """
        app_subnet_type = (
            ec2.SubnetType.PRIVATE_WITH_EGRESS
            if self.uses_nat_egress
            else ec2.SubnetType.PRIVATE_ISOLATED
        )

        return ec2.Vpc(
            self,
            "Vpc",
            vpc_name=f"{self.config.project}-{self.config.env_name}-vpc",
            ip_addresses=ec2.IpAddresses.cidr(self.config.vpc_cidr),
            max_azs=self.config.max_azs,
            nat_gateways=self.config.nat_gateways if self.uses_nat_egress else 0,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name=PUBLIC_SUBNET_GROUP,
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                ),
                ec2.SubnetConfiguration(
                    name=APP_SUBNET_GROUP,
                    subnet_type=app_subnet_type,
                    cidr_mask=20,
                ),
                ec2.SubnetConfiguration(
                    name=DATA_SUBNET_GROUP,
                    subnet_type=ec2.SubnetType.PRIVATE_ISOLATED,
                    cidr_mask=24,
                ),
            ],
        )

    # ------------------------------------------------------------------
    # Security groups
    # ------------------------------------------------------------------
    def _create_security_groups(
        self,
    ) -> tuple[
        ec2.SecurityGroup, ec2.SecurityGroup, ec2.SecurityGroup, ec2.SecurityGroup
    ]:
        """Create the Environment's four security groups."""
        prefix = f"{self.config.project}-{self.config.env_name}"

        # Load balancer: the only component with ingress from the internet.
        alb_sg = ec2.SecurityGroup(
            self,
            "AlbSecurityGroup",
            vpc=self.vpc,
            security_group_name=f"{prefix}-sg-alb",
            description="HTTP/HTTPS ingress from the internet to the load balancer",
            allow_all_outbound=True,
        )
        alb_sg.add_ingress_rule(
            peer=ec2.Peer.any_ipv4(),
            connection=ec2.Port.tcp(HTTP_PORT),
            description="HTTP from the internet (redirected to HTTPS)",
        )
        alb_sg.add_ingress_rule(
            peer=ec2.Peer.any_ipv4(),
            connection=ec2.Port.tcp(HTTPS_PORT),
            description="HTTPS from the internet",
        )

        # Frontend: accepts traffic from the ALB only.
        frontend_sg = ec2.SecurityGroup(
            self,
            "FrontendSecurityGroup",
            vpc=self.vpc,
            security_group_name=f"{prefix}-sg-frontend",
            description="Frontend ECS tasks in private subnets",
            allow_all_outbound=True,
        )
        frontend_sg.add_ingress_rule(
            peer=alb_sg,
            connection=ec2.Port.tcp(FRONTEND_PORT),
            description="Frontend SSR from the load balancer",
        )

        # Backend_API: accepts traffic from the ALB only.
        backend_sg = ec2.SecurityGroup(
            self,
            "BackendSecurityGroup",
            vpc=self.vpc,
            security_group_name=f"{prefix}-sg-backend",
            description="Backend_API ECS tasks in private subnets",
            allow_all_outbound=True,
        )
        backend_sg.add_ingress_rule(
            peer=alb_sg,
            connection=ec2.Port.tcp(BACKEND_PORT),
            description="Backend API from the load balancer",
        )

        # Database: accepts traffic from the Backend_API only.
        database_sg = ec2.SecurityGroup(
            self,
            "DatabaseSecurityGroup",
            vpc=self.vpc,
            security_group_name=f"{prefix}-sg-database",
            description="Database in isolated private subnets",
            allow_all_outbound=False,
        )
        database_sg.add_ingress_rule(
            peer=backend_sg,
            connection=ec2.Port.tcp(DATABASE_PORT),
            description="PostgreSQL from the Backend_API",
        )

        return alb_sg, frontend_sg, backend_sg, database_sg

    # ------------------------------------------------------------------
    # NAT-less egress: VPC endpoints
    # ------------------------------------------------------------------
    def _create_vpc_endpoints(self) -> ec2.SecurityGroup:
        """Create the VPC endpoints of ``endpoints`` mode.

        The interface endpoints live in the application tier and accept HTTPS
        only from the Frontend and Backend_API security groups.
        """
        prefix = f"{self.config.project}-{self.config.env_name}"

        endpoints_sg = ec2.SecurityGroup(
            self,
            "VpcEndpointsSecurityGroup",
            vpc=self.vpc,
            security_group_name=f"{prefix}-sg-vpc-endpoints",
            description="VPC interface endpoints (NAT-less egress)",
            allow_all_outbound=False,
        )
        for name, source in (
            ("Frontend", self.frontend_security_group),
            ("Backend", self.backend_security_group),
        ):
            endpoints_sg.add_ingress_rule(
                peer=source,
                connection=ec2.Port.tcp(HTTPS_PORT),
                description=f"HTTPS from {name} to the VPC endpoints",
            )

        interface_services = {
            "EcrApiEndpoint": ec2.InterfaceVpcEndpointAwsService.ECR,
            "EcrDockerEndpoint": ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
            "CloudWatchLogsEndpoint": ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS,
            "SecretsManagerEndpoint": ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER,
        }
        for endpoint_id, service in interface_services.items():
            self.vpc.add_interface_endpoint(
                endpoint_id,
                service=service,
                subnets=self.app_subnets,
                security_groups=[endpoints_sg],
                private_dns_enabled=True,
                # No automatic rule from the VPC CIDR: ingress is granted only
                # by security group reference.
                open=False,
            )

        # ECR image layers are pulled from S3 (gateway endpoint).
        self.vpc.add_gateway_endpoint(
            "S3Endpoint",
            service=ec2.GatewayVpcEndpointAwsService.S3,
            subnets=[self.app_subnets],
        )

        return endpoints_sg
