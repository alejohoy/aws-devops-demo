# Feature: aws-devops-infrastructure, Property 4: IAM policies without resource
# wildcards — For every generated valid Environment configuration, every IAM
# policy in the synthesized templates specifies concrete resources: no statement
# with an Allow effect uses Resource: "*" except for the actions included in an
# explicit exception list of actions that AWS does not allow to be restricted by
# resource.
"""Property 4: IAM policies without resource wildcards.

**Validates: Requirements 8.1**

Consumes the same strategy and the same memoized synthesis as property 3
(:mod:`tests.properties.synthesized_templates`), so that each generated
Environment configuration is synthesized only once for the three template
properties.

Over the templates of the 6 Environment stacks, **every** policy document is
walked:

* the managed and identity policies (``AWS::IAM::Policy``,
  ``AWS::IAM::ManagedPolicy``);
* the inline policies of the roles (``AWS::IAM::Role`` → ``Policies``);
* the resource policies of any other resource type (for example the
  ``RepositoryPolicyText`` of an ECR repository or the policy of an SNS topic),
  detected generically by the presence of ``Statement``.

Trust policies (``AssumeRolePolicyDocument``) are excluded because they do not
declare ``Resource``: they identify the principal authorized to assume the role
(:data:`TRUST_POLICY_PROPERTIES`).

Every statement with an ``Allow`` effect must specify concrete resources.
``Resource: "*"`` is admitted only when **all** of its actions are in
:data:`RESOURCE_WILDCARD_ALLOWED_ACTIONS`, the explicit list of actions that AWS
does not allow to be restricted by resource. The failure message identifies the
stack, the logical id of the resource, the document path and the action.
"""

from collections.abc import Iterator, Mapping

from hypothesis import given, settings

from config.environments import EnvironmentConfig
from tests.properties.synthesized_templates import (
    SynthesizedEnvironment,
    iter_resources,
    synthesize_environment,
    valid_env_configs,
)

IAM_POLICY_TYPE = "AWS::IAM::Policy"
IAM_MANAGED_POLICY_TYPE = "AWS::IAM::ManagedPolicy"
IAM_ROLE_TYPE = "AWS::IAM::Role"

#: Properties that contain trust policies: they describe *who* can assume the
#: role through ``Principal`` and do not admit ``Resource``, so the property
#: does not apply to them.
TRUST_POLICY_PROPERTIES = frozenset({"AssumeRolePolicyDocument"})

#: Total resource wildcard: the only form the property forbids. An ARN with a
#: suffix wildcard (for example ``arn:aws:logs:...:log-group:/x/y:*``) does
#: identify concrete Environment resources and is admissible.
RESOURCE_WILDCARD = "*"

#: Actions for which AWS does not allow restricting the resource, so that the
#: only valid specification is ``Resource: "*"``. Each exception is justified
#: individually; extending this list is an explicit security decision.
#:
#: * ``ecr:GetAuthorizationToken``: returns the authentication token of the
#:   account registry, not of a repository, so it admits no resource. It is
#:   granted by the task execution roles that CDK generates for the
#:   Backend_API and the Frontend when they pull their image from the
#:   Environment's ECR repositories.
#:
#: The other classic CDK exception, ``logs:CreateLogGroup`` (the group does not
#: exist yet when the permission is evaluated), is deliberately **not** on the
#: list: the ``EcsWebService`` construct declares the log group in the IaC, so
#: the execution role only receives ``logs:CreateLogStream`` and
#: ``logs:PutLogEvents`` over the concrete ARN of that group. Adding an action
#: here widens the permitted surface and is therefore an explicit security
#: decision.
RESOURCE_WILDCARD_ALLOWED_ACTIONS = frozenset({"ecr:GetAuthorizationToken"})


def _as_list(value: object) -> list:
    """Normalizes a policy field that admits a single value or a list."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _iter_policy_documents(
    resource: dict,
) -> Iterator[tuple[str, Mapping]]:
    """Yields ``(path, document)`` for each policy of the resource.

    Documents are detected generically (any ``Mapping`` with a ``Statement`` key
    inside ``Properties``), which covers identity policies, policies inlined in
    roles and resource policies at the same time, and discards the trust
    policies of :data:`TRUST_POLICY_PROPERTIES`.
    """

    def walk(node: object, path: tuple[object, ...]) -> Iterator[tuple[str, Mapping]]:
        if isinstance(node, Mapping):
            if "Statement" in node:
                yield _format_path(path), node
                return
            for key, value in node.items():
                yield from walk(value, (*path, key))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from walk(value, (*path, index))

    for key, value in resource.get("Properties", {}).items():
        if key in TRUST_POLICY_PROPERTIES:
            continue
        yield from walk(value, (key,))


def _format_path(path: tuple[object, ...]) -> str:
    """Formats a template path as ``Policies[0].PolicyDocument``."""
    rendered = ""
    for part in path:
        if isinstance(part, int):
            rendered += f"[{part}]"
        else:
            rendered += f".{part}" if rendered else str(part)
    return rendered


def _iter_allow_statements(
    env: SynthesizedEnvironment,
) -> Iterator[tuple[str, str, str, str, dict]]:
    """Iterates over the ``Allow`` statements of every Environment policy.

    Yields ``(domain, logical id, type, document path, statement)``.
    """
    for domain, logical_id, resource in iter_resources(env):
        resource_type = resource.get("Type", "")
        for path, document in _iter_policy_documents(resource):
            for statement in _as_list(document.get("Statement")):
                if not isinstance(statement, Mapping):
                    continue
                if statement.get("Effect") != "Allow":
                    continue
                yield domain, logical_id, resource_type, path, dict(statement)


# Feature: aws-devops-infrastructure, Property 4: IAM policies without resource wildcards
@settings(max_examples=100, deadline=None)
@given(config=valid_env_configs())
def test_property_4_iam_policies_have_no_resource_wildcards(
    config: EnvironmentConfig,
) -> None:
    """No ``Allow`` statement uses ``Resource: "*"`` outside the exceptions."""
    env = synthesize_environment(config)

    inspected_documents = 0
    inspected_statements = 0

    for domain, logical_id, resource_type, path, statement in _iter_allow_statements(env):
        inspected_statements += 1
        resources = _as_list(statement.get("Resource"))
        actions = [
            action
            for action in _as_list(statement.get("Action"))
            if isinstance(action, str)
        ]

        if RESOURCE_WILDCARD not in resources:
            continue

        # The statement uses the total wildcard: it is only admissible if *all*
        # of its actions are in the explicit exception list (Req 8.1).
        offending = sorted(set(actions) - RESOURCE_WILDCARD_ALLOWED_ACTIONS)
        assert not offending, (
            f"the policy '{path}' of resource '{logical_id}' ({resource_type}) "
            f"of stack '{domain}' of Environment '{config.env_name}' grants "
            f"Resource: \"*\" to the action(s) {offending}, which do admit "
            "restriction by resource"
        )
        # An Allow over "*" without declared actions (or with non-literal
        # actions) cannot be justified against the exception list.
        assert actions, (
            f"the policy '{path}' of resource '{logical_id}' ({resource_type}) "
            f"of stack '{domain}' grants Resource: \"*\" without declaring "
            "literal actions that would justify the exception"
        )

    # Count of inspected documents: prevents the property from holding
    # vacuously if the synthesis stopped producing IAM policies.
    for _domain, _logical_id, resource in iter_resources(env):
        inspected_documents += sum(1 for _ in _iter_policy_documents(resource))

    assert inspected_documents > 0, "the Environment produced no policy to inspect"
    assert inspected_statements > 0, "the Environment produced no Allow statement"

    # Identity policies are the vehicle for least privilege in the Environment:
    # their absence would mean the property stopped observing anything.
    identity_policies = [
        logical_id
        for _domain, logical_id, resource in iter_resources(env)
        if resource.get("Type") in {IAM_POLICY_TYPE, IAM_MANAGED_POLICY_TYPE}
    ]
    assert identity_policies, "the Environment declares no IAM identity policies"
