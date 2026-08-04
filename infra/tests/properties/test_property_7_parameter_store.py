# Feature: aws-devops-infrastructure, Property 7: Parameter_Store isolation and
# absence of synth-time lookups — For every generated valid Environment
# configuration, the synthesized templates satisfy all of the following: every
# parameter reference in the `Secrets` field of the Backend_API and Frontend
# container definitions resolves to a Parameter_Store parameter created by the
# stacks of that same Environment (or to a Secrets_Manager secret of that same
# Environment); every parameter created by the Environment is a plain `String`
# parameter whose name starts with that Environment's prefix
# `/{project}/{environment}/`, and no parameter falls under another
# Environment's prefix; every IAM statement that grants a Parameter_Store read
# action restricts its resources to ARNs under that same prefix; and no template
# contains a synth-time Parameter_Store lookup (no resolved `{{resolve:ssm:...}}`
# marker and no value read from the lookup context).
"""Property 7: Parameter_Store isolation and absence of synth-time lookups.

**Validates: Requirements 2.3, 3.3, 8.2, 13.1, 13.2, 13.3, 13.4, 13.5**

Consumes the same strategy and the same memoized synthesis as properties 3, 4
and 5 (:mod:`tests.properties.synthesized_templates`), so each generated
Environment configuration is synthesized only once for the four template
properties.

Property 3 states that nothing sensitive travels as a *value* in the templates,
whatever the source of a ``Secrets`` entry. This property is the complement: it
constrains *which* references are admissible and how far the permission to read
them reaches. Four invariants are checked over the 6 stacks of the Environment:

1. **References resolve inside the Environment** (Reqs 2.3, 3.3, 8.2, 13.3):
   every ``Secrets[].ValueFrom`` entry of the Backend_API and Frontend container
   definitions resolves to a Parameter_Store parameter created by the stacks of
   that same Environment, or to a Secrets_Manager secret of that same
   Environment. An entry that resolves to something else — a hardcoded ARN, a
   value, a reference to a resource outside the Environment — fails.
2. **Every parameter is plain and lives under the Environment prefix**
   (Reqs 13.1, 13.2): every ``AWS::SSM::Parameter`` has ``Type: String`` (never
   ``SecureString``: this path carries non-sensitive configuration only and
   secrets stay in Secrets_Manager) and a name starting with
   ``/{project}/{environment}/``, with no parameter under another Environment's
   prefix.
3. **Read permission is bounded by the prefix** (Reqs 8.1, 13.5): every IAM
   statement granting an ``ssm:GetParameter*`` action — the statement of the task
   role and the ones CDK derives from each ``secrets`` entry for the execution
   role — restricts its resources to ARNs under that same prefix, so no identity
   of the Environment can read another Environment's configuration.
4. **No value is read at synthesis time** (Req 13.4): no template contains a
   ``{{resolve:ssm:`` marker, no template parameter reads an Environment value
   from Parameter_Store at deployment time, and no value carries the placeholder
   CDK writes when a context lookup runs with no credentials. Because the test
   suite runs with no AWS credentials configured, the synthesis itself succeeding
   is the primary check for that requirement; these assertions are what keeps a
   lookup from being introduced silently later.

Every failure message identifies the stack, the logical id and the offending
name or ARN.

References are compared after resolving them: an ARN in a template is an
``Fn::Join`` mixing literals, pseudo parameters and ``Ref`` entries, so
:func:`_resolve` rebuilds the string it will have at deployment time
(substituting each ``Ref`` to a parameter with the parameter's full path) and the
invariants are stated over that resolved string. Anything that cannot be
resolved is marked as such and fails the assertion instead of passing silently.
"""

from collections.abc import Iterator, Mapping

from hypothesis import given, settings

from app_constructs.environment_parameters import PARAMETER_KEYS
from config.environments import EnvironmentConfig
from stacks.compute_stack import BACKEND_COMPONENT, FRONTEND_COMPONENT
from tests.properties.synthesized_templates import (
    ENV_NAMES,
    STACK_DOMAINS,
    SynthesizedEnvironment,
    iter_outputs,
    iter_resources,
    synthesize_environment,
    valid_env_configs,
    walk_strings,
)

PARAMETER_TYPE = "AWS::SSM::Parameter"
TASK_DEFINITION_TYPE = "AWS::ECS::TaskDefinition"
SECRET_TYPE = "AWS::SecretsManager::Secret"
SECRET_ATTACHMENT_TYPE = "AWS::SecretsManager::SecretTargetAttachment"

#: Resource types whose ``Ref`` returns the ARN of a Secrets_Manager secret:
#: together with the exports that publish them, they are the only admissible
#: non-Parameter_Store references in ``Secrets[].ValueFrom``.
SECRET_ARN_REF_TYPES = frozenset({SECRET_TYPE, SECRET_ATTACHMENT_TYPE})

#: The only parameter type the Environment may create (Req 13.2). A
#: ``SecureString`` here would mean a secret left Secrets_Manager.
PLAIN_PARAMETER_TYPE = "String"

#: Prefix of the Parameter_Store read actions the property bounds by path. It
#: covers ``GetParameter``, ``GetParameters``, ``GetParametersByPath`` (task
#: role) and ``GetParameterHistory`` (added by CDK's ``grant_read`` on the
#: execution role).
PARAMETER_READ_ACTION_PREFIX = "ssm:GetParameter"

#: Marker of a Parameter_Store value resolved into the template. Its presence
#: would mean the value, and not the reference, ended up in the template.
SYNTH_TIME_LOOKUP_MARKER = "{{resolve:ssm:"

#: Placeholder CDK writes into a template when a **context lookup** runs with no
#: AWS credentials (``ssm.StringParameter.value_from_lookup``). Finding it means
#: a value was read from the lookup context (Req 13.4).
LOOKUP_CONTEXT_VALUE_MARKER = "dummy-value-for-"

#: Template parameter type that reads a Parameter_Store value at deployment time
#: (``ssm.StringParameter.value_for_string_parameter``).
LOOKUP_TEMPLATE_PARAMETER_TYPE = "AWS::SSM::Parameter::Value"

#: The only admissible path for a template parameter of that type: the CDK
#: bootstrap version, which every CDK stack declares. It is deployment
#: scaffolding of the account, not Environment configuration, and it lives
#: outside ``/{project}/{environment}/``.
BOOTSTRAP_PARAMETER_PATH_PREFIX = "/cdk-bootstrap/"

#: Container environment variables each component receives from Parameter_Store
#: (Reqs 2.3, 3.3). The Frontend consumes the four documented keys; the
#: Backend_API is the origin of ``BACKEND_API_URL``, so it does not consume it.
FRONTEND_PARAMETER_VARIABLES = frozenset(PARAMETER_KEYS)
BACKEND_PARAMETER_VARIABLES = FRONTEND_PARAMETER_VARIABLES - {"BACKEND_API_URL"}

#: Prefix of the marker used for a template fragment that could not be resolved
#: to a literal string, so that it can never accidentally satisfy an assertion.
UNRESOLVED_PREFIX = "<unresolved:"


def _path_prefix(config: EnvironmentConfig, env_name: str | None = None) -> str:
    """Parameter_Store path prefix of an Environment of the project (Req 13.1)."""
    return f"/{config.project}/{env_name or config.env_name}/"


def _foreign_path_prefixes(config: EnvironmentConfig) -> tuple[str, ...]:
    """Prefixes of the other Environments the strategy can generate (Req 13.5)."""
    return tuple(
        _path_prefix(config, env_name)
        for env_name in ENV_NAMES
        if env_name != config.env_name
    )


def _parameter_names_by_logical_id(env: SynthesizedEnvironment) -> dict[str, dict[str, str]]:
    """Full path of every parameter, keyed by stack domain and logical id.

    Logical ids are unique per template, so the map is nested by domain to keep a
    ``Ref`` resolvable only against the template that declares it.
    """
    names: dict[str, dict[str, str]] = {domain: {} for domain in STACK_DOMAINS}
    for domain, logical_id, resource in iter_resources(env, PARAMETER_TYPE):
        names[domain][logical_id] = resource["Properties"]["Name"]
    return names


def _secret_arn_logical_ids(env: SynthesizedEnvironment) -> dict[str, set[str]]:
    """Logical ids whose ``Ref`` returns a secret ARN, keyed by stack domain."""
    ids: dict[str, set[str]] = {domain: set() for domain in STACK_DOMAINS}
    for domain, logical_id, resource in iter_resources(env):
        if resource.get("Type") in SECRET_ARN_REF_TYPES:
            ids[domain].add(logical_id)
    return ids


def _secret_arn_export_names(env: SynthesizedEnvironment) -> set[str]:
    """Exports of the Environment whose value is one of its secret ARNs.

    The Database credentials live in the database stack and are consumed by the
    compute stack, so the reference arrives there as ``Fn::ImportValue``. Each
    export is resolved against the output that produces it to confirm its value
    is the ``Ref`` of a Secrets_Manager resource of this same Environment.
    """
    secret_ids = _secret_arn_logical_ids(env)
    names: set[str] = set()
    for domain, _name, output in iter_outputs(env):
        export_name = output.get("Export", {}).get("Name")
        value = output.get("Value")
        if (
            isinstance(export_name, str)
            and isinstance(value, Mapping)
            and value.get("Ref") in secret_ids[domain]
        ):
            names.add(export_name)
    return names


def _resolve(
    node: object,
    config: EnvironmentConfig,
    parameter_names: Mapping[str, str],
) -> str:
    """Rebuild the literal string a template fragment resolves to.

    Substitutes the pseudo parameters and every ``Ref`` to a Parameter_Store
    parameter of the same template with the parameter's full path, which is what
    CloudFormation does at deployment time. Any fragment that cannot be resolved
    yields a :data:`UNRESOLVED_PREFIX` marker, so it fails the assertion that
    consumes it instead of passing silently.
    """
    if isinstance(node, str):
        return node
    if isinstance(node, Mapping):
        if "Fn::Join" in node:
            delimiter, fragments = node["Fn::Join"]
            return delimiter.join(
                _resolve(fragment, config, parameter_names) for fragment in fragments
            )
        if "Ref" in node:
            reference = node["Ref"]
            pseudo = {
                "AWS::Partition": "aws",
                "AWS::Region": config.region,
                "AWS::AccountId": config.account,
            }
            if reference in pseudo:
                return pseudo[reference]
            if reference in parameter_names:
                return parameter_names[reference]
            return f"{UNRESOLVED_PREFIX}Ref {reference}>"
        return f"{UNRESOLVED_PREFIX}{sorted(node)}>"
    return f"{UNRESOLVED_PREFIX}{type(node).__name__}>"


def _references(value_from: object) -> list[Mapping]:
    """Intrinsic functions the reference is built from, in template order.

    A reference by ARN is an ``Fn::Join`` mixing literals with the intrinsics
    that resolve the resource; a plain string carries no reference at all and
    yields an empty list, which fails the assertion that consumes it.
    """
    if not isinstance(value_from, Mapping):
        return []
    if "Fn::Join" in value_from:
        _delimiter, fragments = value_from["Fn::Join"]
        return [fragment for fragment in fragments if isinstance(fragment, Mapping)]
    return [value_from]


def _iter_container_secrets(
    env: SynthesizedEnvironment,
) -> Iterator[tuple[str, str, str, str, object]]:
    """Yields ``(domain, logical id, component, variable, ValueFrom)`` entries.

    Restricted to the container definitions of the two Sample_Application
    components, which are the ones the property is stated over.
    """
    for domain, logical_id, resource in iter_resources(env, TASK_DEFINITION_TYPE):
        for container in resource["Properties"]["ContainerDefinitions"]:
            component = container.get("Name")
            if component not in {BACKEND_COMPONENT, FRONTEND_COMPONENT}:
                continue
            for entry in container.get("Secrets", []):
                yield domain, logical_id, component, entry["Name"], entry["ValueFrom"]


def _as_list(value: object) -> list:
    """Normalizes a policy field that admits a single value or a list."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _iter_parameter_read_statements(
    env: SynthesizedEnvironment,
) -> Iterator[tuple[str, str, dict]]:
    """Yields ``(domain, logical id, statement)`` per Parameter_Store read grant.

    Walks every policy document of every resource (identity policies, policies
    inlined in a role and resource policies) and keeps the ``Allow`` statements
    that grant at least one ``ssm:GetParameter*`` action.
    """

    def documents(node: object) -> Iterator[Mapping]:
        if isinstance(node, Mapping):
            if "Statement" in node:
                yield node
                return
            for value in node.values():
                yield from documents(value)
        elif isinstance(node, list):
            for value in node:
                yield from documents(value)

    for domain, logical_id, resource in iter_resources(env):
        for document in documents(resource.get("Properties", {})):
            for statement in _as_list(document.get("Statement")):
                if not isinstance(statement, Mapping):
                    continue
                if statement.get("Effect") != "Allow":
                    continue
                actions = [
                    action
                    for action in _as_list(statement.get("Action"))
                    if isinstance(action, str)
                ]
                if any(
                    action.startswith(PARAMETER_READ_ACTION_PREFIX) for action in actions
                ):
                    yield domain, logical_id, dict(statement)


# Feature: aws-devops-infrastructure, Property 7: Parameter_Store isolation and absence of synth-time lookups
@settings(max_examples=100, deadline=None)
@given(config=valid_env_configs())
def test_property_7_parameter_store_isolation_and_no_synth_time_lookups(
    config: EnvironmentConfig,
) -> None:
    """Parameters stay inside the Environment prefix and are never read at synth."""
    env = synthesize_environment(config)

    prefix = _path_prefix(config)
    foreign_prefixes = _foreign_path_prefixes(config)
    parameter_names = _parameter_names_by_logical_id(env)
    secret_ids = _secret_arn_logical_ids(env)
    secret_exports = _secret_arn_export_names(env)

    # ------------------------------------------------------------------
    # 1. Every parameter is plain String and under the Environment prefix
    #    (Reqs 13.1, 13.2, 13.5)
    # ------------------------------------------------------------------
    created_names: set[str] = set()
    for domain, logical_id, resource in iter_resources(env, PARAMETER_TYPE):
        properties = resource["Properties"]
        name = properties["Name"]
        location = (
            f"parameter '{logical_id}' of stack '{domain}' of Environment "
            f"'{config.env_name}'"
        )

        assert properties.get("Type") == PLAIN_PARAMETER_TYPE, (
            f"{location} declares Type = {properties.get('Type')!r} instead of "
            f"'{PLAIN_PARAMETER_TYPE}': non-sensitive configuration only travels "
            "through Parameter_Store and secrets stay in Secrets_Manager"
        )
        assert isinstance(name, str) and name.startswith(prefix), (
            f"{location} is named {name!r}, which is outside this Environment's "
            f"prefix '{prefix}'"
        )
        for foreign in foreign_prefixes:
            assert not name.startswith(foreign), (
                f"{location} is named {name!r}, under the prefix '{foreign}' of "
                "another Environment"
            )
        created_names.add(name)

    # Anti-vacuity: the documented keys of the Environment do exist, so the
    # invariants above are stated over real parameters (Req 13.1).
    expected_names = {f"{prefix}{key}" for key in PARAMETER_KEYS.values()}
    missing_names = sorted(expected_names - created_names)
    assert not missing_names, (
        f"Environment '{config.env_name}' does not create the parameters "
        f"{missing_names}"
    )

    # ------------------------------------------------------------------
    # 2. Every container reference resolves inside the Environment
    #    (Reqs 2.3, 3.3, 8.2, 13.3)
    # ------------------------------------------------------------------
    referenced: dict[str, set[str]] = {
        BACKEND_COMPONENT: set(),
        FRONTEND_COMPONENT: set(),
    }
    for domain, logical_id, component, variable, value_from in _iter_container_secrets(env):
        location = (
            f"variable '{variable}' of container '{component}' in task definition "
            f"'{logical_id}' of stack '{domain}' of Environment '{config.env_name}'"
        )
        references = _references(value_from)
        assert references, (
            f"{location} does not reference any resource: {value_from!r}"
        )

        parameter_references = [
            reference["Ref"]
            for reference in references
            if reference.get("Ref") in parameter_names[domain]
        ]
        if parameter_references:
            # A Parameter_Store reference: exactly one parameter of this same
            # stack, resolved to its ARN, and its path under the Environment
            # prefix (Reqs 13.3, 13.5).
            assert len(parameter_references) == 1, (
                f"{location} references several parameters: {parameter_references}"
            )
            resolved = _resolve(value_from, config, parameter_names[domain])
            assert ":ssm:" in resolved and ":parameter" in resolved, (
                f"{location} is not a Parameter_Store ARN: {resolved}"
            )
            assert f":parameter{prefix}" in resolved, (
                f"{location} resolves to {resolved}, outside this Environment's "
                f"prefix '{prefix}'"
            )
            referenced[component].add(variable)
            continue

        # Not a parameter: the only other admissible source is a
        # Secrets_Manager secret of this same Environment, referenced directly
        # or imported from the export of another stack of the Environment
        # (Reqs 2.2, 8.2).
        sources = [
            reference
            for reference in references
            if reference.get("Ref") in secret_ids[domain]
            or reference.get("Fn::ImportValue") in secret_exports
        ]
        assert len(sources) == 1, (
            f"{location} resolves neither to a Parameter_Store parameter nor to "
            f"a Secrets_Manager secret of this Environment: {value_from!r}"
        )

    # Anti-vacuity: each component consumes the keys it is documented to receive
    # from Parameter_Store (Reqs 2.3, 3.3).
    for component, expected_variables in (
        (BACKEND_COMPONENT, BACKEND_PARAMETER_VARIABLES),
        (FRONTEND_COMPONENT, FRONTEND_PARAMETER_VARIABLES),
    ):
        missing_variables = sorted(expected_variables - referenced[component])
        assert not missing_variables, (
            f"container '{component}' of Environment '{config.env_name}' does "
            f"not receive {missing_variables} from Parameter_Store"
        )

    # ------------------------------------------------------------------
    # 3. Read permission never reaches beyond the Environment prefix
    #    (Reqs 8.1, 13.5)
    # ------------------------------------------------------------------
    read_statements = 0
    for domain, logical_id, statement in _iter_parameter_read_statements(env):
        read_statements += 1
        location = (
            f"the statement of resource '{logical_id}' of stack '{domain}' of "
            f"Environment '{config.env_name}'"
        )
        resources = _as_list(statement.get("Resource"))
        assert resources, f"{location} grants a read with no declared resource"

        for resource_arn in resources:
            resolved = _resolve(resource_arn, config, parameter_names[domain])
            assert resolved != "*", (
                f"{location} grants an ssm:GetParameter* action over every "
                "resource"
            )
            assert f":parameter{prefix}" in resolved, (
                f"{location} grants an ssm:GetParameter* action over "
                f"{resolved}, which is not under this Environment's prefix "
                f"'{prefix}'"
            )
            for foreign in foreign_prefixes:
                assert foreign not in resolved, (
                    f"{location} grants an ssm:GetParameter* action over "
                    f"{resolved}, which matches the prefix '{foreign}' of "
                    "another Environment"
                )

    assert read_statements > 0, (
        f"Environment '{config.env_name}' grants no Parameter_Store read: the "
        "scoping invariant would hold vacuously"
    )

    # ------------------------------------------------------------------
    # 4. No value is read from Parameter_Store at synthesis time (Req 13.4)
    # ------------------------------------------------------------------
    for domain in STACK_DOMAINS:
        template = env.templates[domain]

        for path, text in walk_strings(template):
            assert SYNTH_TIME_LOOKUP_MARKER not in text, (
                f"stack '{domain}' of Environment '{config.env_name}' resolves a "
                f"Parameter_Store value at {path}: {text}"
            )
            assert LOOKUP_CONTEXT_VALUE_MARKER not in text, (
                f"stack '{domain}' of Environment '{config.env_name}' carries a "
                f"value read from the lookup context at {path}: {text}"
            )

        for name, parameter in template.get("Parameters", {}).items():
            if not str(parameter.get("Type", "")).startswith(
                LOOKUP_TEMPLATE_PARAMETER_TYPE
            ):
                continue
            default = str(parameter.get("Default", ""))
            # The CDK bootstrap version is account scaffolding, not Environment
            # configuration: it is the only admissible exception.
            assert default.startswith(BOOTSTRAP_PARAMETER_PATH_PREFIX), (
                f"the template parameter '{name}' of stack '{domain}' of "
                f"Environment '{config.env_name}' reads '{default}' from "
                "Parameter_Store instead of referencing it by ARN"
            )
            assert not default.startswith(prefix), (
                f"the template parameter '{name}' of stack '{domain}' reads the "
                f"Environment parameter '{default}' instead of referencing it "
                "by ARN"
            )
