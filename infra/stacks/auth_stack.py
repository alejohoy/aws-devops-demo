"""Authentication stack: Cognito User Pool and App Client per Environment.

Provisions the Authentication_Service on an AWS managed identity service
(Amazon Cognito), with its whole configuration declared in the IaC (Req 5.1).
Each Environment has its own User Pool and its own App Client, so no users,
tokens or configuration are shared between Environments (Req 5.5).

The password policy (at least 8 characters including one uppercase letter, one
lowercase letter, one digit and one special character — Req 5.3) and the
validity of the issued JWTs (Req 5.6) are defined in the IaC, taking the access
and identity token validity from the Environment configuration.
"""

from aws_cdk import CfnOutput, Duration, Environment, RemovalPolicy, Stack
from aws_cdk import aws_cognito as cognito
from constructs import Construct

from config.environments import EnvironmentConfig

#: Name of the production Environment (pool retained after the stack is destroyed).
PROD_ENV_NAME = "prod"

#: Default refresh token validity: 30 days (Req 5.6).
REFRESH_TOKEN_VALIDITY_DAYS = 30


class AuthStack(Stack):
    """Authentication_Service managed with Amazon Cognito (Req 5.1).

    Exposes ``user_pool`` and ``user_pool_client`` as public attributes so the
    compute stack can inject their identifiers into the Backend_API and Frontend
    containers (Reqs 2.3, 3.3).
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: EnvironmentConfig,
        refresh_token_validity_days: int = REFRESH_TOKEN_VALIDITY_DAYS,
        **kwargs,
    ) -> None:
        # {project}-{environment}-{domain} naming convention, with an
        # independent stack per Environment (Reqs 5.5, 6.8).
        kwargs.setdefault("stack_name", f"{config.project}-{config.env_name}-auth")
        kwargs.setdefault(
            "env",
            Environment(account=config.account or None, region=config.region or None),
        )
        kwargs.setdefault(
            "description",
            f"Authentication service for Environment {config.env_name} ({config.project})",
        )
        super().__init__(scope, construct_id, **kwargs)

        self.config = config
        is_prod = config.env_name == PROD_ENV_NAME

        # Independent User Pool per Environment (Req 5.5) with a password policy
        # defined in the IaC: at least 8 characters including one uppercase
        # letter, one lowercase letter, one digit and one symbol (Req 5.3).
        self.user_pool = cognito.UserPool(
            self,
            "UserPool",
            user_pool_name=f"{config.project}-{config.env_name}-users",
            # Self sign-up with email verification: the user receives the
            # confirmation of their registration (Req 5.2).
            self_sign_up_enabled=True,
            sign_in_aliases=cognito.SignInAliases(email=True),
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            standard_attributes=cognito.StandardAttributes(
                email=cognito.StandardAttribute(required=True, mutable=True),
            ),
            password_policy=cognito.PasswordPolicy(
                min_length=8,
                require_lowercase=True,
                require_uppercase=True,
                require_digits=True,
                require_symbols=True,
            ),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            # In prod the user pool survives the destruction of the stack; in
            # non-prod it is deleted so no residual resources are left behind.
            removal_policy=RemovalPolicy.RETAIN if is_prod else RemovalPolicy.DESTROY,
        )

        # Public App Client (no secret) for the Frontend's SRP flow, with JWT
        # validity parameterized from the configuration: access and identity
        # tokens use `token_validity_minutes` (60 min by default) and the refresh
        # token defaults to 30 days (Req 5.6).
        self.user_pool_client = self.user_pool.add_client(
            "AppClient",
            user_pool_client_name=f"{config.project}-{config.env_name}-web",
            generate_secret=False,
            auth_flows=cognito.AuthFlow(user_srp=True),
            # Does not reveal whether a user exists when credentials are
            # invalid: the rejection is generic (Req 5.7).
            prevent_user_existence_errors=True,
            access_token_validity=Duration.minutes(config.token_validity_minutes),
            id_token_validity=Duration.minutes(config.token_validity_minutes),
            refresh_token_validity=Duration.days(refresh_token_validity_days),
        )

        # Non-sensitive identifiers required by the Frontend and the Backend_API
        # to validate the Environment's tokens (Reqs 2.3, 3.3).
        CfnOutput(
            self,
            "UserPoolId",
            value=self.user_pool.user_pool_id,
            description="Cognito User Pool ID of the Environment",
        )
        CfnOutput(
            self,
            "UserPoolClientId",
            value=self.user_pool_client.user_pool_client_id,
            description="Public App Client ID (SRP flow)",
        )

    @property
    def user_pool_id(self) -> str:
        """User Pool ID of the Environment."""
        return self.user_pool.user_pool_id

    @property
    def user_pool_client_id(self) -> str:
        """Public App Client ID of the Environment."""
        return self.user_pool_client.user_pool_client_id
