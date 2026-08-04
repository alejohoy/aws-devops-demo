"""Reusable Parameter_Store configuration construct (Reqs 13.1, 13.2).

Creates the Parameter_Store parameters that hold the non-sensitive configuration
consumed by the Backend_API and the Frontend of one Environment, under the path
prefix ``/{project}/{environment}/``. That prefix is the isolation unit: the
parameters themselves, the ``grant_read`` given to the ECS execution role and the
statement of the task role are all bounded by it, so no Environment can read the
configuration of another Environment (Req 13.5).

Every parameter is a plain ``String`` parameter in the standard tier: this
construct carries non-sensitive configuration only. No ``SecureString`` is ever
created here and no secret travels through Parameter_Store — the Database
credentials stay in Secrets_Manager (Reqs 4.4, 13.2).

The initial value of each parameter comes either from the
:class:`~config.environments.EnvironmentConfig` declaration, which remains the
single source of truth in code (Req 6.9), or from a construct object of the same
Environment passed in by the caller (the public URL of the load balancer and the
identifiers of the Authentication_Service), which the construct cannot derive on
its own. Parameters are **created** and referenced **by ARN**; the CDK APIs that
read a value during synthesis (``ssm.StringParameter.value_from_lookup`` and
``ssm.StringParameter.value_for_string_parameter``) are deliberately not used,
because they would require AWS credentials at synthesis time and would bake the
value into the template, defeating the purpose of a runtime reference
(Reqs 13.4, 13.6).

The construct only publishes the values. Injecting them into the containers is
the caller's job: it reads :attr:`EnvironmentParameters.parameters` — keyed by
the container environment variable name — and wraps each entry with
``ecs.Secret.from_ssm_parameter`` so the reference in the task definition is an
ARN and never a value (Reqs 13.3, 8.2).
"""

from collections.abc import Mapping

from aws_cdk import ArnFormat, Stack
from aws_cdk import aws_ssm as ssm
from constructs import Construct

from config.environments import EnvironmentConfig

#: Container environment variable name -> parameter key under the Environment's
#: path prefix (Req 13.1). The key is the variable name so the caller can build
#: the ``secrets`` mapping of the container definition directly from it.
PARAMETER_KEYS: dict[str, str] = {
    "BACKEND_API_URL": "backend-api-url",
    "COGNITO_USER_POOL_ID": "cognito-user-pool-id",
    "COGNITO_CLIENT_ID": "cognito-client-id",
    "AWS_REGION": "aws-region",
}

#: Logical id of each parameter inside the construct, per variable name.
_CONSTRUCT_IDS: dict[str, str] = {
    "BACKEND_API_URL": "BackendApiUrl",
    "COGNITO_USER_POOL_ID": "CognitoUserPoolId",
    "COGNITO_CLIENT_ID": "CognitoClientId",
    "AWS_REGION": "AwsRegion",
}

#: Human-readable description of each parameter, shown in the console.
_DESCRIPTIONS: dict[str, str] = {
    "BACKEND_API_URL": "Public entry point the Frontend calls server-side",
    "COGNITO_USER_POOL_ID": "Cognito User Pool of the Environment",
    "COGNITO_CLIENT_ID": "Cognito App Client of the Environment",
    "AWS_REGION": "AWS region of the Environment",
}


class EnvironmentParameters(Construct):
    """Non-sensitive configuration of an Environment in Parameter_Store.

    Public attributes:

    - ``backend_api_url``, ``cognito_user_pool_id``, ``cognito_client_id`` and
      ``aws_region``: the four created parameters, to grant read access on a
      single one or to reference it individually.
    - ``parameters``: the same parameters keyed by the container environment
      variable name (``BACKEND_API_URL``, ``COGNITO_USER_POOL_ID``,
      ``COGNITO_CLIENT_ID``, ``AWS_REGION``), so the compute stack can build the
      container ``secrets`` mapping without repeating the names (Req 13.3).
    - ``path_prefix``: ``/{project}/{environment}/``, the isolation unit of the
      Environment.
    - ``parameter_arn_pattern``: the ARN pattern
      ``arn:{partition}:ssm:{region}:{account}:parameter/{project}/{environment}/*``
      used to scope the task role statement to this Environment's path and to no
      other (Reqs 8.1, 13.5).
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: EnvironmentConfig,
        backend_api_url: str,
        cognito_user_pool_id: str,
        cognito_client_id: str,
    ) -> None:
        super().__init__(scope, construct_id)

        self.config = config
        self.path_prefix = f"/{config.project}/{config.env_name}/"

        stack = Stack.of(self)
        # The pattern the task role statement is scoped with: it matches every
        # parameter of this Environment and no parameter of another one
        # (Req 13.5). ``format_arn`` resolves partition, region and account from
        # the stack, so the pattern stays correct in any partition.
        self.parameter_arn_pattern = stack.format_arn(
            service="ssm",
            resource="parameter",
            resource_name=f"{config.project}/{config.env_name}/*",
            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
        )

        # Initial values: the region comes from the Environment declaration
        # (Req 6.9) and the rest from constructs of the same Environment passed
        # in by the caller, which this construct cannot derive.
        values: dict[str, str] = {
            "BACKEND_API_URL": backend_api_url,
            "COGNITO_USER_POOL_ID": cognito_user_pool_id,
            "COGNITO_CLIENT_ID": cognito_client_id,
            # Parameter_Store rejects an empty value; when the Environment does
            # not declare a region, the one the stack is deployed to is used.
            "AWS_REGION": config.region or stack.region,
        }

        created: dict[str, ssm.StringParameter] = {
            variable: self._create_parameter(variable, value)
            for variable, value in values.items()
        }
        #: Parameters keyed by the container environment variable name (Req 13.3).
        self.parameters: Mapping[str, ssm.StringParameter] = created

        self.backend_api_url = created["BACKEND_API_URL"]
        self.cognito_user_pool_id = created["COGNITO_USER_POOL_ID"]
        self.cognito_client_id = created["COGNITO_CLIENT_ID"]
        self.aws_region = created["AWS_REGION"]

    def parameter_name(self, variable: str) -> str:
        """Full path of the parameter injected as ``variable`` (Req 13.1)."""
        return f"{self.path_prefix}{PARAMETER_KEYS[variable]}"

    def _create_parameter(self, variable: str, value: str) -> ssm.StringParameter:
        """Create one plain ``String`` parameter of the Environment (Req 13.2).

        ``ssm.StringParameter`` produces a parameter of type ``String``: the
        construct never creates a ``SecureString``, because it publishes
        non-sensitive configuration only and secrets stay in Secrets_Manager
        (Reqs 4.4, 13.2). The standard tier is free and enough for these values.
        """
        return ssm.StringParameter(
            self,
            _CONSTRUCT_IDS[variable],
            parameter_name=self.parameter_name(variable),
            string_value=value,
            tier=ssm.ParameterTier.STANDARD,
            description=(
                f"{_DESCRIPTIONS[variable]} "
                f"({self.config.project}/{self.config.env_name})"
            ),
        )
