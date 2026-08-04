"""Unit assertion tests over the observability stack template.

They synthesize ``ObservabilityStack`` (together with its supporting stacks:
network, repositories, authentication, database and compute) for the dev and prod
Environments and verify over the resulting templates:

- Backend_API availability alarm over ``UnHealthyHostCount`` with threshold and
  consecutive evaluations parameterized per Environment (Reqs 9.3, 9.4);
- 5xx response alarm of the public entry point with a threshold taken from the
  Environment configuration (Req 9.3);
- every alarm notifies the Environment SNS topic, whose email subscription is
  also parameterizable (Req 9.5);
- application log groups with a naming convention per component and Environment
  and retention taken from the configuration (Reqs 9.1, 9.6). The log groups are
  created by the ``EcsWebService`` construct next to each service, so they are
  verified over the compute stack template.
"""

import dataclasses

import pytest
from aws_cdk import App
from aws_cdk.assertions import Template

from config.environments import EnvironmentConfig, get_dev_config, get_prod_config
from config.validation import normalize_config, validate_config
from stacks.auth_stack import AuthStack
from stacks.compute_stack import BACKEND_COMPONENT, FRONTEND_COMPONENT, ComputeStack
from stacks.database_stack import ALLOCATED_STORAGE_GIB, DatabaseStack
from stacks.network_stack import NetworkStack
from stacks.observability_stack import (
    ALB_5XX_EXPRESSION,
    DEFAULT_RDS_CPU_THRESHOLD_PERCENT,
    UNHEALTHY_HOST_THRESHOLD,
    ObservabilityStack,
    default_free_storage_threshold_bytes,
)
from stacks.repository_stack import RepositoryStack

ALARM_TYPE = "AWS::CloudWatch::Alarm"
TOPIC_TYPE = "AWS::SNS::Topic"
SUBSCRIPTION_TYPE = "AWS::SNS::Subscription"
LOG_GROUP_TYPE = "AWS::Logs::LogGroup"

#: Notification email used in the synthesized Environments (Req 9.5).
ALERT_EMAIL = "operations@example.com"


# ----------------------------------------------------------------------
# Synthesis and template reading helpers
# ----------------------------------------------------------------------
def _observable_config(config: EnvironmentConfig) -> EnvironmentConfig:
    """Adds the notification channel of the Environment (Req 9.5)."""
    return dataclasses.replace(config, alert_email=ALERT_EMAIL)


def _synth(config: EnvironmentConfig) -> tuple[Template, Template]:
    """Synthesizes observability and compute of the Environment with its dependencies."""
    config = normalize_config(config)
    validate_config(config)
    app = App()
    suffix = config.env_name
    network = NetworkStack(app, f"Network-{suffix}", config=config)
    repositories = RepositoryStack(app, f"Repository-{suffix}", config=config)
    auth = AuthStack(app, f"Auth-{suffix}", config=config)
    database = DatabaseStack(app, f"Database-{suffix}", config=config, network=network)
    compute = ComputeStack(
        app,
        f"Compute-{suffix}",
        config=config,
        network=network,
        repositories=repositories,
        auth=auth,
        database=database,
    )
    observability = ObservabilityStack(
        app,
        f"Observability-{suffix}",
        config=config,
        compute=compute,
        database=database,
    )
    return Template.from_stack(observability), Template.from_stack(compute)


@pytest.fixture(scope="module")
def dev_templates() -> tuple[Template, Template]:
    return _synth(_observable_config(get_dev_config()))


@pytest.fixture(scope="module")
def prod_templates() -> tuple[Template, Template]:
    return _synth(_observable_config(get_prod_config()))


@pytest.fixture(scope="module")
def dev_without_email_templates() -> tuple[Template, Template]:
    return _synth(get_dev_config())


def _templates(
    fixture_name: str, request: pytest.FixtureRequest
) -> tuple[Template, Template, EnvironmentConfig]:
    """Observability and compute templates along with the expected configuration."""
    observability, compute = request.getfixturevalue(fixture_name)
    base = get_dev_config() if fixture_name == "dev_templates" else get_prod_config()
    return observability, compute, _observable_config(base)


def _alarms(template: Template) -> dict[str, dict]:
    """Properties of every alarm of the template, indexed by name."""
    alarms = {
        resource["Properties"]["AlarmName"]: resource["Properties"]
        for resource in template.find_resources(ALARM_TYPE).values()
    }
    assert len(alarms) == len(template.find_resources(ALARM_TYPE))
    return alarms


def _alarm(template: Template, config: EnvironmentConfig, suffix: str) -> dict:
    """Properties of the alarm whose name ends with ``suffix``."""
    name = f"{config.project}-{config.env_name}-{suffix}"
    alarms = _alarms(template)
    assert name in alarms, f"the alarm '{name}' was not found: {sorted(alarms)}"
    return alarms[name]


def _topic_logical_id(template: Template) -> str:
    """Logical id of the single SNS topic of the Environment."""
    topics = template.find_resources(TOPIC_TYPE)
    assert len(topics) == 1, "a single alarm topic per Environment was expected"
    return next(iter(topics))


def _log_groups(template: Template) -> dict[str, dict]:
    """Properties of the log groups of the template, indexed by name."""
    return {
        resource["Properties"]["LogGroupName"]: resource["Properties"]
        for resource in template.find_resources(LOG_GROUP_TYPE).values()
    }


# ----------------------------------------------------------------------
# Reqs 9.3, 9.4: Backend_API availability alarm
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_templates", "prod_templates"])
def test_backend_availability_alarm_watches_unhealthy_hosts(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """A sustained unhealthy task triggers the alarm (Reqs 9.3, 9.4)."""
    observability, _, config = _templates(fixture_name, request)

    alarm = _alarm(observability, config, f"{BACKEND_COMPONENT}-unhealthy-hosts")

    assert alarm["MetricName"] == "UnHealthyHostCount"
    assert alarm["Namespace"] == "AWS/ApplicationELB"
    assert alarm["Statistic"] == "Maximum"
    assert alarm["Threshold"] == UNHEALTHY_HOST_THRESHOLD == 1
    assert alarm["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    # Consecutive evaluations and period taken from the IaC (Reqs 9.3, 9.4).
    assert alarm["EvaluationPeriods"] == config.alarm_evaluation_periods == 3
    assert alarm["Period"] <= 300
    # With no data the service cannot be claimed to be healthy.
    assert alarm["TreatMissingData"] == "breaching"


def test_evaluation_periods_of_every_alarm_come_from_the_configuration() -> None:
    """Changing the Environment evaluations changes every alarm (Req 9.3)."""
    config = _observable_config(
        dataclasses.replace(get_dev_config(), alarm_evaluation_periods=5)
    )

    observability, _ = _synth(config)

    for alarm in _alarms(observability).values():
        assert alarm["EvaluationPeriods"] == 5


# ----------------------------------------------------------------------
# Req 9.3: 5xx error alarm of the public entry point
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_templates", "prod_templates"])
def test_error_rate_alarm_uses_the_configured_5xx_threshold(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """The 5xx threshold of the entry point is an IaC parameter (Req 9.3)."""
    observability, _, config = _templates(fixture_name, request)

    alarm = _alarm(observability, config, "alb-5xx")

    assert alarm["Threshold"] == config.alb_5xx_threshold
    assert alarm["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert alarm["EvaluationPeriods"] == config.alarm_evaluation_periods

    # The metric adds up the load balancer 5xx and the application ones.
    expressions = [
        query["Expression"]
        for query in alarm["Metrics"]
        if "Expression" in query
    ]
    assert expressions == [ALB_5XX_EXPRESSION]
    metric_names = {
        query["MetricStat"]["Metric"]["MetricName"]
        for query in alarm["Metrics"]
        if "MetricStat" in query
    }
    assert metric_names == {"HTTPCode_ELB_5XX_Count", "HTTPCode_Target_5XX_Count"}


def test_custom_5xx_threshold_reaches_the_template() -> None:
    """Changing the threshold in the configuration changes the template (Req 9.3)."""
    config = _observable_config(
        dataclasses.replace(get_dev_config(), alb_5xx_threshold=25)
    )

    observability, _ = _synth(config)

    assert _alarm(observability, config, "alb-5xx")["Threshold"] == 25


# ----------------------------------------------------------------------
# Req 9.2: Database alarms
# ----------------------------------------------------------------------
def test_database_alarms_watch_cpu_and_free_storage(
    dev_templates: tuple[Template, Template],
) -> None:
    """The Database is watched by CPU and free storage (Req 9.2)."""
    observability, _ = dev_templates
    config = _observable_config(get_dev_config())

    cpu = _alarm(observability, config, "database-cpu")
    assert cpu["MetricName"] == "CPUUtilization"
    assert cpu["Namespace"] == "AWS/RDS"
    assert cpu["Threshold"] == DEFAULT_RDS_CPU_THRESHOLD_PERCENT
    assert cpu["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"

    storage = _alarm(observability, config, "database-free-storage")
    assert storage["MetricName"] == "FreeStorageSpace"
    assert storage["Namespace"] == "AWS/RDS"
    assert storage["Threshold"] == default_free_storage_threshold_bytes(
        ALLOCATED_STORAGE_GIB
    )
    # Free storage alerts below the threshold, not above it.
    assert storage["ComparisonOperator"] == "LessThanOrEqualToThreshold"


# ----------------------------------------------------------------------
# Req 9.5: alarm notification through the Environment channel
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_templates", "prod_templates"])
def test_every_alarm_notifies_the_environment_topic(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """Every alarm publishes into the Environment SNS topic (Req 9.5)."""
    observability, _, config = _templates(fixture_name, request)

    topic_id = _topic_logical_id(observability)
    alarms = _alarms(observability)
    assert len(alarms) == 4

    for name, alarm in alarms.items():
        assert alarm["AlarmActions"] == [{"Ref": topic_id}], (
            f"the alarm '{name}' does not notify the Environment topic"
        )
        # The description identifies the affected Environment in the notification.
        assert config.env_name in alarm["AlarmDescription"]


@pytest.mark.parametrize("fixture_name", ["dev_templates", "prod_templates"])
def test_notification_channel_is_configured_per_environment(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """The notification destination comes from the configuration (Req 9.5)."""
    observability, _, config = _templates(fixture_name, request)

    topic = observability.find_resources(TOPIC_TYPE)[
        _topic_logical_id(observability)
    ]["Properties"]
    assert topic["TopicName"] == f"{config.project}-{config.env_name}-alarms"

    subscriptions = [
        resource["Properties"]
        for resource in observability.find_resources(SUBSCRIPTION_TYPE).values()
    ]
    assert len(subscriptions) == 1
    assert subscriptions[0]["Protocol"] == "email"
    assert subscriptions[0]["Endpoint"] == config.alert_email == ALERT_EMAIL


def test_without_alert_email_the_topic_exists_without_subscribers(
    dev_without_email_templates: tuple[Template, Template],
) -> None:
    """Without a configured email the alarms still have a destination (Req 9.5)."""
    observability, _ = dev_without_email_templates

    # The topic is created anyway: the alarms keep their action and it can be
    # subscribed manually; the synthesis warns about the missing parameter.
    topic_id = _topic_logical_id(observability)
    observability.resource_count_is(SUBSCRIPTION_TYPE, 0)
    for alarm in _alarms(observability).values():
        assert alarm["AlarmActions"] == [{"Ref": topic_id}]


# ----------------------------------------------------------------------
# Reqs 9.1, 9.6: log groups per component and Environment with retention
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["dev_templates", "prod_templates"])
def test_application_logs_are_centralized_per_component_and_environment(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    """One log group per component and Environment, with IaC retention (Reqs 9.1, 9.6)."""
    _, compute, config = _templates(fixture_name, request)

    log_groups = _log_groups(compute)

    expected_names = {
        f"/{config.project}/{config.env_name}/{component}"
        for component in (BACKEND_COMPONENT, FRONTEND_COMPONENT)
    }
    # The naming convention allows filtering per Environment and per component
    # (Req 9.6).
    assert set(log_groups) == expected_names

    for properties in log_groups.values():
        assert properties["RetentionInDays"] == config.log_retention_days


def test_custom_log_retention_reaches_the_template() -> None:
    """Changing the Environment retention changes the template (Reqs 9.1, 9.6)."""
    config = _observable_config(
        dataclasses.replace(get_dev_config(), log_retention_days=30)
    )

    _, compute = _synth(config)

    for properties in _log_groups(compute).values():
        assert properties["RetentionInDays"] == 30


def test_production_keeps_a_longer_log_retention_than_development(
    dev_templates: tuple[Template, Template],
    prod_templates: tuple[Template, Template],
) -> None:
    """prod keeps the logs longer through configuration only (Req 9.6)."""
    _, dev_compute = dev_templates
    _, prod_compute = prod_templates

    dev_retentions = {
        properties["RetentionInDays"] for properties in _log_groups(dev_compute).values()
    }
    prod_retentions = {
        properties["RetentionInDays"]
        for properties in _log_groups(prod_compute).values()
    }

    assert dev_retentions == {get_dev_config().log_retention_days}
    assert prod_retentions == {get_prod_config().log_retention_days}
    assert min(prod_retentions) > max(dev_retentions)
