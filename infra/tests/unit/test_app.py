"""Unit tests for the CDK application assembly (``infra/app.py``).

They verify the IaC entry point:

- the 6 stacks per Environment are instantiated with the
  ``{project}-{environment}-{domain}`` naming convention, in independent
  CloudFormation stacks per Environment (Reqs 6.2, 6.4, 6.8);
- the dependencies between stacks are resolved by passing construct objects, so
  that the assembly declares the deployment order
  ``network`` → ``database`` → ``compute`` → ``observability`` (Req 6.3);
- the ``Project``, ``Environment`` and ``ManagedBy`` tags are propagated to the
  resources of every Environment (Req 8.7);
- the configuration is validated before instantiating any stack: an invalid
  configuration aborts the synthesis without creating stacks (Reqs 1.7, 4.3).
"""

import dataclasses

import pytest
from aws_cdk import App, Stack
from aws_cdk.assertions import Template

import app as cdk_app
from config.environments import get_dev_config, get_prod_config
from config.validation import ConfigValidationError

#: Expected stack domains of each Environment (Req 6.8).
EXPECTED_DOMAINS = (
    "network",
    "repository",
    "auth",
    "database",
    "compute",
    "observability",
)

#: Environments supported by the code base (Req 6.2).
EXPECTED_ENVIRONMENTS = ("dev", "prod")


@pytest.fixture(scope="module")
def built_app(tmp_path_factory) -> App:
    """Complete CDK application, built only once per module."""
    outdir = tmp_path_factory.mktemp("cdk-out")
    return cdk_app.build_app(App(outdir=str(outdir)))


@pytest.fixture(scope="module")
def assembly(built_app: App):
    """Synthesized assembly: dependencies materialize when synthesizing."""
    return built_app.synth()


def _stacks_by_name(app: App) -> dict[str, Stack]:
    return {
        child.stack_name: child
        for child in app.node.children
        if isinstance(child, Stack)
    }


def test_instantiates_six_stacks_per_environment_with_naming_convention(
    built_app: App,
) -> None:
    """Each Environment has its 6 stacks named {project}-{environment}-{domain}."""
    stacks = _stacks_by_name(built_app)
    project = get_dev_config().project

    expected_names = {
        f"{project}-{env_name}-{domain}"
        for env_name in EXPECTED_ENVIRONMENTS
        for domain in EXPECTED_DOMAINS
    }
    assert set(stacks) == expected_names


def test_stack_dependencies_define_the_deployment_order(assembly) -> None:
    """Passing constructs between stacks materializes the design graph."""
    project = get_dev_config().project
    artifacts = {artifact.stack_name: artifact for artifact in assembly.stacks}

    def dependency_names(env_name: str, domain: str) -> set[str]:
        artifact = artifacts[f"{project}-{env_name}-{domain}"]
        return {
            dependency.stack_name
            for dependency in artifact.dependencies
            if hasattr(dependency, "stack_name")
        }

    for env_name in EXPECTED_ENVIRONMENTS:
        prefix = f"{project}-{env_name}"
        assert dependency_names(env_name, "network") == set()
        assert dependency_names(env_name, "database") == {f"{prefix}-network"}
        assert dependency_names(env_name, "compute") == {
            f"{prefix}-network",
            f"{prefix}-repository",
            f"{prefix}-auth",
            f"{prefix}-database",
        }
        assert dependency_names(env_name, "observability") == {
            f"{prefix}-compute",
            f"{prefix}-database",
        }


@pytest.mark.parametrize("env_name", EXPECTED_ENVIRONMENTS)
def test_global_resource_tagging(built_app: App, env_name: str) -> None:
    """Taggable resources carry Project, Environment and ManagedBy (Req 8.7)."""
    stacks = _stacks_by_name(built_app)
    project = get_dev_config().project
    template = Template.from_stack(stacks[f"{project}-{env_name}-network"])

    vpc_tags = {
        tag["Key"]: tag["Value"]
        for resource in template.find_resources("AWS::EC2::VPC").values()
        for tag in resource["Properties"]["Tags"]
    }
    assert vpc_tags[cdk_app.PROJECT_TAG] == project
    assert vpc_tags[cdk_app.ENVIRONMENT_TAG] == env_name
    assert vpc_tags[cdk_app.MANAGED_BY_TAG] == cdk_app.MANAGED_BY_VALUE


def test_image_tag_comes_from_the_context(tmp_path) -> None:
    """The CI_CD_Pipeline image tag arrives through CDK context (Req 7.7)."""
    commit_sha = "a1b2c3d"
    app = App(
        outdir=str(tmp_path),
        context={cdk_app.IMAGE_TAG_CONTEXT_KEY: commit_sha},
    )
    assert cdk_app.resolve_image_tag(app) == commit_sha


def test_default_image_tag(tmp_path, monkeypatch) -> None:
    """Without context or environment variable the default tag is used."""
    monkeypatch.delenv(cdk_app.IMAGE_TAG_ENV_VAR, raising=False)
    app = App(outdir=str(tmp_path))
    assert cdk_app.resolve_image_tag(app) == cdk_app.DEFAULT_IMAGE_TAG


def test_invalid_configuration_aborts_before_instantiating_stacks(
    tmp_path, monkeypatch
) -> None:
    """An invalid configuration fails the synthesis without creating any stack."""
    invalid_dev = dataclasses.replace(get_dev_config(), backend_desired_count=0)
    monkeypatch.setattr(
        cdk_app,
        "get_environments",
        lambda: {"dev": invalid_dev, "prod": get_prod_config()},
    )

    app = App(outdir=str(tmp_path))
    with pytest.raises(ConfigValidationError) as error:
        cdk_app.build_app(app)

    assert error.value.parameter == "backend_desired_count"
    assert _stacks_by_name(app) == {}
