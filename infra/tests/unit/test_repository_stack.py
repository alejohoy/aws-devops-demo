"""Unit assertion tests over the registry stack template.

They synthesize ``RepositoryStack`` for the dev and prod Environments and verify
with ``aws_cdk.assertions`` that each Environment provisions its own
Container_Registry (Req 7.6):

- exactly 2 ECR repositories per Environment (``backend-api`` and ``frontend``);
- image scanning on push enabled in both repositories;
- lifecycle policy that expires untagged images and bounds the number of
  retained tagged images;
- ``{project}/{environment}/{component}`` naming convention, so that the dev and
  prod repositories are independent;
- URIs published as outputs for the CI_CD_Pipeline, with export names per
  Environment.
"""

import json

import pytest
from aws_cdk import App
from aws_cdk.assertions import Match, Template

from config.environments import EnvironmentConfig, get_dev_config, get_prod_config
from config.validation import normalize_config, validate_config
from stacks.repository_stack import (
    MAX_TAGGED_IMAGES,
    UNTAGGED_IMAGE_EXPIRATION_DAYS,
    RepositoryStack,
)

COMPONENTS = ("backend-api", "frontend")


# ----------------------------------------------------------------------
# Synthesis and template reading helpers
# ----------------------------------------------------------------------
def _synth(config: EnvironmentConfig) -> Template:
    """Synthesizes the registry stack of the given Environment."""
    config = normalize_config(config)
    validate_config(config)
    app = App()
    stack = RepositoryStack(app, f"Repository-{config.env_name}", config=config)
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def dev_template() -> Template:
    return _synth(get_dev_config())


@pytest.fixture(scope="module")
def prod_template() -> Template:
    return _synth(get_prod_config())


def _repositories_by_name(template: Template) -> dict[str, dict]:
    """ECR repositories of the template, indexed by repository name."""
    return {
        resource["Properties"]["RepositoryName"]: resource
        for resource in template.find_resources("AWS::ECR::Repository").values()
    }


def _lifecycle_rules(resource: dict) -> list[dict]:
    """Rules of the lifecycle policy (stored as embedded JSON)."""
    policy = resource["Properties"]["LifecyclePolicy"]["LifecyclePolicyText"]
    return json.loads(policy)["rules"]


# ----------------------------------------------------------------------
# Req 7.6: two repositories per Environment with per-Environment naming
# ----------------------------------------------------------------------
@pytest.mark.parametrize(("env_name", "config"), [("dev", get_dev_config()), ("prod", get_prod_config())])
def test_each_environment_provisions_two_named_repositories(
    env_name: str,
    config: EnvironmentConfig,
    dev_template: Template,
    prod_template: Template,
) -> None:
    """Each Environment creates a repository per component with its own name (Req 7.6)."""
    template = dev_template if env_name == "dev" else prod_template

    template.resource_count_is("AWS::ECR::Repository", 2)
    assert set(_repositories_by_name(template)) == {
        f"{config.project}/{config.env_name}/{component}" for component in COMPONENTS
    }


def test_repository_names_do_not_collide_between_environments(
    dev_template: Template, prod_template: Template
) -> None:
    """The dev and prod repositories are independent (Req 7.6)."""
    dev_names = set(_repositories_by_name(dev_template))
    prod_names = set(_repositories_by_name(prod_template))

    assert dev_names.isdisjoint(prod_names)


# ----------------------------------------------------------------------
# Req 7.6: image scanning on push
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_all_repositories_scan_images_on_push(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """Both repositories enable image scanning on push (Req 7.6)."""
    template = dev_template if env_name == "dev" else prod_template

    repositories = _repositories_by_name(template)
    assert len(repositories) == 2
    for resource in repositories.values():
        assert resource["Properties"]["ImageScanningConfiguration"] == {
            "ScanOnPush": True
        }


# ----------------------------------------------------------------------
# Req 7.6: lifecycle policy
# ----------------------------------------------------------------------
@pytest.mark.parametrize("env_name", ["dev", "prod"])
def test_all_repositories_declare_lifecycle_policy(
    env_name: str, dev_template: Template, prod_template: Template
) -> None:
    """Each repository expires untagged images and bounds the tagged ones (Req 7.6)."""
    template = dev_template if env_name == "dev" else prod_template

    repositories = _repositories_by_name(template)
    assert len(repositories) == 2
    for name, resource in repositories.items():
        rules = _lifecycle_rules(resource)
        assert [rule["rulePriority"] for rule in rules] == [1, 2], name

        untagged, tagged = rules
        assert untagged["selection"]["tagStatus"] == "untagged"
        assert untagged["selection"]["countType"] == "sinceImagePushed"
        assert untagged["selection"]["countUnit"] == "days"
        assert untagged["selection"]["countNumber"] == UNTAGGED_IMAGE_EXPIRATION_DAYS
        assert untagged["action"] == {"type": "expire"}

        assert tagged["selection"]["tagStatus"] == "any"
        assert tagged["selection"]["countType"] == "imageCountMoreThan"
        assert tagged["selection"]["countNumber"] == MAX_TAGGED_IMAGES
        assert tagged["action"] == {"type": "expire"}


# ----------------------------------------------------------------------
# Reqs 7.6, 7.7: URIs published as outputs per Environment
# ----------------------------------------------------------------------
@pytest.mark.parametrize(("env_name", "config"), [("dev", get_dev_config()), ("prod", get_prod_config())])
def test_repository_uris_are_exported_per_environment(
    env_name: str,
    config: EnvironmentConfig,
    dev_template: Template,
    prod_template: Template,
) -> None:
    """The URIs are exported with per-Environment names for the CI_CD_Pipeline (Req 7.6)."""
    template = dev_template if env_name == "dev" else prod_template
    prefix = f"{config.project}-{config.env_name}"

    for output_id, component in (
        ("BackendRepositoryUri", "backend"),
        ("FrontendRepositoryUri", "frontend"),
    ):
        template.has_output(
            output_id,
            Match.object_like(
                {"Export": {"Name": f"{prefix}-{component}-repository-uri"}}
            ),
        )
