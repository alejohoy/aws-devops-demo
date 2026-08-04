# Feature: aws-devops-infrastructure, Property 3: Absence of plaintext secrets
# in the templates — For every generated valid Environment configuration, the
# synthesized CloudFormation templates contain no plaintext credential values:
# the Backend_API container definition references the Database credentials only
# through the Secrets field (by ARN), no environment variable (Environment)
# contains the secret value and no stack output (Outputs) exposes credentials.
"""Property 3: absence of plaintext secrets in the templates.

**Validates: Requirements 2.2, 4.4, 8.2**

Generates valid Environment configurations, synthesizes the 6 Environment
stacks (templates shared with properties 4 and 5 through
:mod:`tests.properties.synthesized_templates`) and verifies over the resulting
templates:

1. **Credentials by ARN**: the Backend_API container definition receives the
   Database credentials exclusively through the ``Secrets`` field, whose
   ``ValueFrom`` is the Secrets Manager secret ARN plus the field name, with no
   value embedded at all (Reqs 2.2, 8.2). The property is stated over the
   *values*, not over the exact set of fields: ``Secrets`` is the single
   injection mechanism for every externalized value, so besides the credentials
   it also carries the non-sensitive per-Environment configuration published in
   Parameter_Store. Whichever source an entry comes from, only an ARN may appear
   in the template; the complementary invariants about *which* parameters may be
   referenced belong to property 7.
2. **No credentials in environment variables**: no environment variable of any
   container shares its name with a credential injected by secret, nor carries
   a credential name, nor resolves the secret content (Reqs 2.2, 8.2).
3. **No credentials in the outputs**: no output of any of the 6 stacks exposes
   credentials; the only secret-related output is its ARN (Reqs 4.4, 8.2).
4. **Password never materialized**: the secret declares its generation
   (``GenerateSecretString``) instead of a literal value, and the only dynamic
   reference to the secret content in the whole Environment is the one
   CloudFormation resolves at deployment time for the RDS instance master
   password (Req 4.4).

Point 4 is the only exception in the Environment and it is declared explicitly
in :data:`SECRET_VALUE_ALLOWED_LOCATIONS`: even there the template contains a
dynamic reference (``{{resolve:secretsmanager:...}}``), not the password.
"""

import re

from hypothesis import given, settings

from config.environments import EnvironmentConfig
from stacks.compute_stack import BACKEND_COMPONENT
from tests.properties.synthesized_templates import (
    iter_outputs,
    iter_resources,
    synthesize_environment,
    valid_env_configs,
    walk_strings,
)

TASK_DEFINITION_TYPE = "AWS::ECS::TaskDefinition"
SECRET_TYPE = "AWS::SecretsManager::Secret"
SECRET_ATTACHMENT_TYPE = "AWS::SecretsManager::SecretTargetAttachment"
DB_INSTANCE_TYPE = "AWS::RDS::DBInstance"

#: Resource types whose ``Ref`` returns the ARN of a Secrets Manager secret:
#: they are the only admissible references in ``Secrets.ValueFrom``.
SECRET_ARN_REF_TYPES = frozenset({SECRET_TYPE, SECRET_ATTACHMENT_TYPE})

#: Marker of a dynamic reference to the *content* of a secret. It is the way a
#: credential value could leak into a template.
SECRET_VALUE_MARKER = "{{resolve:secretsmanager:"

#: The only location in the Environment where a reference to the secret content
#: is admitted: the RDS instance master password, which CloudFormation resolves
#: at deployment time from Secrets Manager (Req 4.4). Even there the template
#: only contains the reference, never the password.
SECRET_VALUE_ALLOWED_LOCATIONS = frozenset({(DB_INSTANCE_TYPE, "MasterUserPassword")})

#: Credentials and connection data that the Backend_API receives by secret:
#: injected variable name -> field of the RDS JSON secret (Req 2.2).
DB_SECRET_FIELDS = {
    "DB_HOST": "host",
    "DB_PORT": "port",
    "DB_NAME": "dbname",
    "DB_USER": "username",
    "DB_PASSWORD": "password",
}

#: Environment variable names that would give away a plaintext credential.
#: It deliberately does not include "secret": the Backend_API receives the
#: *name* of the secret (``DB_SECRET_NAME``) so it can identify it during its
#: fail-fast startup without knowing its value (Req 8.3).
CREDENTIAL_NAME_PATTERN = re.compile(r"pass(word|wd)?|pwd|credential", re.IGNORECASE)

#: Output names that would give away a credential exposed by the stack.
#: ``SecretArn`` is admissible: an ARN identifies the secret, it does not
#: reveal it.
OUTPUT_CREDENTIAL_NAME_PATTERN = re.compile(
    r"pass(word|wd)?|pwd|credential|username", re.IGNORECASE
)


def _containers(env, component: str | None = None) -> list[dict]:
    """Container definitions of the Environment, optionally of one component."""
    containers = []
    for _domain, _logical_id, resource in iter_resources(env, TASK_DEFINITION_TYPE):
        for container in resource["Properties"]["ContainerDefinitions"]:
            if component is None or container.get("Name") == component:
                containers.append(container)
    return containers


def _secret_arn_logical_ids(env) -> set[str]:
    """Logical ids whose ``Ref`` returns the ARN of a secret."""
    return {
        logical_id
        for _domain, logical_id, resource in iter_resources(env)
        if resource.get("Type") in SECRET_ARN_REF_TYPES
    }


def _secret_arn_export_names(env) -> set[str]:
    """Exports of other stacks whose value is the ARN of an Environment secret.

    The compute stack consumes the secret of the database stack, so in its
    template the reference arrives as ``Fn::ImportValue``. The export is
    resolved against the output that produces it to check that its value is the
    secret ARN (``Ref`` of a Secrets Manager resource) and nothing else.
    """
    secret_ids = _secret_arn_logical_ids(env)
    names = set()
    for _domain, _name, output in iter_outputs(env):
        export_name = output.get("Export", {}).get("Name")
        value = output.get("Value")
        if (
            export_name
            and isinstance(value, dict)
            and value.get("Ref") in secret_ids
        ):
            names.add(export_name)
    return names


def _assert_arn_reference(env, value_from: object, field: str) -> None:
    """Verifies that ``value_from`` is "secret ARN + field", with no values.

    Expected format (the one produced by ``ecs.Secret.from_secrets_manager``):
    ``Fn::Join["", [<reference to the secret ARN>, ":<field>::"]]``.
    """
    assert isinstance(value_from, dict), f"ValueFrom of {field} is not a reference"
    parts = value_from.get("Fn::Join")
    assert parts is not None, f"ValueFrom of {field} does not reference the secret ARN"
    delimiter, fragments = parts
    assert delimiter == ""

    references = [fragment for fragment in fragments if isinstance(fragment, dict)]
    literals = [fragment for fragment in fragments if isinstance(fragment, str)]
    assert len(references) == 1, f"ValueFrom of {field} must reference a single secret"
    # The only literal is the suffix with the field of the JSON secret: neither
    # username, nor password, nor host appear as a value.
    assert literals == [f":{field}::"], (
        f"ValueFrom of {field} contains unexpected literals: {literals}"
    )

    reference = references[0]
    if "Fn::ImportValue" in reference:
        assert reference["Fn::ImportValue"] in _secret_arn_export_names(env), (
            f"ValueFrom of {field} imports a value that is not the secret ARN"
        )
    else:
        assert reference.get("Ref") in _secret_arn_logical_ids(env), (
            f"ValueFrom of {field} does not reference a Secrets Manager secret"
        )


# Feature: aws-devops-infrastructure, Property 3: Absence of plaintext secrets in the templates
@settings(max_examples=100, deadline=None)
@given(config=valid_env_configs())
def test_property_3_no_plaintext_secrets_in_templates(config: EnvironmentConfig) -> None:
    """Credentials only travel by ARN in ``Secrets``, never as a value."""
    env = synthesize_environment(config)

    # ------------------------------------------------------------------
    # 1. The Backend_API receives the credentials only by ARN (Reqs 2.2, 8.2)
    # ------------------------------------------------------------------
    backend_containers = _containers(env, BACKEND_COMPONENT)
    assert len(backend_containers) == 1
    backend = backend_containers[0]

    injected = {entry["Name"]: entry["ValueFrom"] for entry in backend.get("Secrets", [])}
    # The property is over the *values*, not over the exact field set: ``Secrets``
    # is the single injection mechanism for every externalized value, so it also
    # carries the non-sensitive per-Environment configuration coming from
    # Parameter_Store. What this property requires is that the Database
    # credentials are all in there and that none of them travels as a value; the
    # invariants about *which* parameters may be referenced are Property 7.
    assert set(DB_SECRET_FIELDS) <= set(injected), (
        "the Backend_API must receive the Database credentials through "
        f"the Secrets field: {sorted(injected)}"
    )
    for variable, field in DB_SECRET_FIELDS.items():
        _assert_arn_reference(env, injected[variable], field)

    # ------------------------------------------------------------------
    # 2. No environment variable carries credentials (Reqs 2.2, 8.2)
    # ------------------------------------------------------------------
    for container in _containers(env):
        for entry in container.get("Environment", []):
            name = entry["Name"]
            assert name not in DB_SECRET_FIELDS, (
                f"the variable '{name}' of container '{container.get('Name')}' "
                "duplicates as environment a credential injected by secret"
            )
            assert not CREDENTIAL_NAME_PATTERN.search(name), (
                f"the environment variable '{name}' declares a credential"
            )
            for _path, text in walk_strings(entry.get("Value")):
                assert SECRET_VALUE_MARKER not in text, (
                    f"the environment variable '{name}' resolves the content of "
                    "a secret"
                )

    # ------------------------------------------------------------------
    # 3. No output exposes credentials (Reqs 4.4, 8.2)
    # ------------------------------------------------------------------
    for domain, name, output in iter_outputs(env):
        assert not OUTPUT_CREDENTIAL_NAME_PATTERN.search(name), (
            f"the output '{name}' of stack '{domain}' exposes a credential"
        )
        for _path, text in walk_strings(output.get("Value")):
            assert SECRET_VALUE_MARKER not in text, (
                f"the output '{name}' of stack '{domain}' resolves the content "
                "of a secret"
            )

    # ------------------------------------------------------------------
    # 4. The password is generated and never materialized (Req 4.4)
    # ------------------------------------------------------------------
    secrets = [
        resource for _domain, _logical_id, resource in iter_resources(env, SECRET_TYPE)
    ]
    assert len(secrets) == 1, "the Environment must have a single credentials secret"
    secret_properties = secrets[0]["Properties"]
    assert "GenerateSecretString" in secret_properties, (
        "the credentials must be generated in Secrets Manager (Req 4.4)"
    )
    assert "SecretString" not in secret_properties, (
        "the template must not declare the secret value"
    )

    for domain, logical_id, resource in iter_resources(env):
        resource_type = resource.get("Type")
        for path, text in walk_strings(resource.get("Properties", {})):
            if SECRET_VALUE_MARKER not in text:
                continue
            location = (resource_type, path[0] if path else None)
            assert location in SECRET_VALUE_ALLOWED_LOCATIONS, (
                f"the resource '{logical_id}' ({resource_type}) of stack "
                f"'{domain}' resolves the content of a secret at {location}"
            )
