"""Reusable Parameter_Store configuration construct.

Creates the Parameter_Store parameters that hold the non-sensitive configuration
consumed by the Backend_API and the Frontend of one Environment, under the path
prefix ``/config/{project}/{environment}/``. The leading ``config`` segment is
required, not decorative: AWS reserves parameter names beginning with ``aws`` or
``ssm`` (case-insensitive) and checks the whole name after the leading slash, so
a path starting with the project name ``awsdemo`` is refused at deployment time.
That prefix is the isolation unit: the
parameters themselves, the ``grant_read`` given to the ECS execution role and the
statement of the task role are all bounded by it, so no Environment can read the
configuration of another Environment.

Every parameter is a plain ``String`` parameter in the standard tier: this
construct carries non-sensitive configuration only. No ``SecureString`` is ever
created here and no secret travels through Parameter_Store — the Database
credentials stay in Secrets_Manager.

The initial value of each parameter comes either from the
:class:`~config.environments.EnvironmentConfig` declaration, which remains the
single source of truth in code, or from a construct object of the same
Environment passed in by the caller (the public URL of the load balancer and the
identifiers of the Authentication_Service), which the construct cannot derive on
its own. Parameters are **created** and referenced **by ARN**; the CDK APIs that
read a value during synthesis (``ssm.StringParameter.value_from_lookup`` and
``ssm.StringParameter.value_for_string_parameter``) are deliberately not used,
because they would require AWS credentials at synthesis time and would bake the
value into the template, defeating the purpose of a runtime reference.

The construct only publishes the values. Injecting them into the containers is
the caller's job: it reads :attr:`EnvironmentParameters.parameters` — keyed by
the container environment variable name — and wraps each entry with
``ecs.Secret.from_ssm_parameter`` so the reference in the task definition is an
ARN and never a value.
"""

from collections.abc import Mapping

from aws_cdk import ArnFormat, Stack
from aws_cdk import aws_ssm as ssm
from constructs import Construct

from config.environments import EnvironmentConfig

#: Container environment variable name -> parameter key under the Environment's
#: path prefix. The key is the variable name so the caller can build
#: the ``secrets`` mapping of the container definition directly from it.
PARAMETER_KEYS: dict[str, str] = {
    "BACKEND_API_URL": "backend-api-url",
    "COGNITO_USER_POOL_ID": "cognito-user-pool-id",
    "COGNITO_CLIENT_ID": "cognito-client-id",
    # ``region`` rather than ``aws-region``: shorter, and the path already scopes
    # the value to this project and Environment. The injected container variable
    # stays ``AWS_REGION``, which is what the Sample_Application reads.
    "AWS_REGION": "region",
}

#: Prefixes Parameter_Store reserves for its own use (case-insensitive).
#:
#: The check applies to the **whole name** after the leading slash is stripped,
#: not to each sub-path: ``PutParameter`` rejects ``/awsdemo/dev/region`` with
#: ``No access to reserved parameter name`` because ``awsdemo`` starts with
#: ``aws``. Since ``EnvironmentConfig.project`` is ``awsdemo``, the path could
#: not start with the project name, which is why the namespace segment below
#: exists.
RESERVED_PARAMETER_PREFIXES = ("aws", "ssm")

#: Leading path segment of every parameter this construct creates.
#:
#: It exists solely to keep the name clear of :data:`RESERVED_PARAMETER_PREFIXES`
#: while leaving the project name unchanged everywhere else (stack names, ECR
#: repositories, log groups, alarm names). It also reads as what it is: the
#: namespace holding runtime configuration, rather than the AWS-reserved root.
PARAMETER_NAMESPACE = "config"


def _reserved_prefix(name: str) -> str | None:
    """Return the reserved prefix ``name`` starts with, or ``None``.

    Parameter_Store normalizes the name by dropping the leading slash before
    checking it, so the comparison is made on that normalized form.
    """
    normalized = name.lstrip("/").lower()
    return next(
        (
            prefix
            for prefix in RESERVED_PARAMETER_PREFIXES
            if normalized.startswith(prefix)
        ),
        None,
    )


def validate_parameter_name(name: str) -> None:
    """Reject a name Parameter_Store would refuse to store.

    Synthesis cannot detect this on its own: the template is well formed and
    ``cdk synth`` succeeds, so the constraint only surfaces as a failed
    ``PutParameter`` at deployment time. Checking it here turns that into an
    immediate error, consistent with the fail-fast validation of
    :mod:`config.validation`.
    """
    prefix = _reserved_prefix(name)
    if prefix is not None:
        raise ValueError(
            f"the Parameter_Store name {name!r} starts with the prefix "
            f"{prefix!r}, which AWS reserves (case-insensitive): "
            "PutParameter rejects it at deployment time with 'No access to "
            "reserved parameter name'. Change the leading path segment; the "
            "container variable names are unaffected"
        )


def environment_path_prefix(project: str, env_name: str) -> str:
    """Parameter_Store path prefix of one Environment.

    Single definition of the prefix, so the construct, the IAM scoping and the
    tests cannot drift apart.
    """
    return f"/{PARAMETER_NAMESPACE}/{project}/{env_name}/"


# The namespace is the only part of the path this construct chooses, so it is
# validated once at import instead of per parameter.
validate_parameter_name(f"/{PARAMETER_NAMESPACE}/")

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
      container ``secrets`` mapping without repeating the names.
    - ``path_prefix``: ``/config/{project}/{environment}/``, the isolation unit
      of the Environment.
    - ``parameter_arn_pattern``: the ARN pattern
      ``arn:{partition}:ssm:{region}:{account}:parameter/config/{project}/{environment}/*``
      used to scope the task role statement to this Environment's path and to no
      other.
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
        self.path_prefix = environment_path_prefix(config.project, config.env_name)

        stack = Stack.of(self)
        # The pattern the task role statement is scoped with: it matches every
        # parameter of this Environment and no parameter of another one.
        # ``format_arn`` resolves partition, region and account from
        # the stack, so the pattern stays correct in any partition.
        self.parameter_arn_pattern = stack.format_arn(
            service="ssm",
            resource="parameter",
            resource_name=f"{PARAMETER_NAMESPACE}/{config.project}/{config.env_name}/*",
            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
        )

        # Initial values: the region comes from the Environment declaration
        # and the rest from constructs of the same Environment passed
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
        #: Parameters keyed by the container environment variable name.
        self.parameters: Mapping[str, ssm.StringParameter] = created

        self.backend_api_url = created["BACKEND_API_URL"]
        self.cognito_user_pool_id = created["COGNITO_USER_POOL_ID"]
        self.cognito_client_id = created["COGNITO_CLIENT_ID"]
        self.aws_region = created["AWS_REGION"]

    def parameter_name(self, variable: str) -> str:
        """Full path of the parameter injected as ``variable``."""
        name = f"{self.path_prefix}{PARAMETER_KEYS[variable]}"
        validate_parameter_name(name)
        return name

    def _create_parameter(self, variable: str, value: str) -> ssm.StringParameter:
        """Create one plain ``String`` parameter of the Environment.

        ``ssm.StringParameter`` produces a parameter of type ``String``: the
        construct never creates a ``SecureString``, because it publishes
        non-sensitive configuration only and secrets stay in Secrets_Manager.
        The standard tier is free and enough for these values.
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
