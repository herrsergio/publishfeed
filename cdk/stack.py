from aws_cdk import (
    Stack,
    CfnOutput,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cloudwatch_actions,
    aws_dynamodb as dynamodb,
    aws_lambda as _lambda,
    aws_ssm as ssm,
    aws_events as events,
    aws_events_targets as targets,
    aws_logs as logs,
    aws_s3 as s3,
    aws_sns as sns,
    aws_sns_subscriptions as sns_subscriptions,
    Duration,
    RemovalPolicy,
)
from constructs import Construct

class RssFeedStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # DynamoDB Table: RSSContent
        # Partition Key: url (String)
        # GSI: StatusIndex (status, dateAdded)
        self.rss_table = dynamodb.Table(
            self, "RSSContent",
            partition_key=dynamodb.Attribute(name="url", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN
        )
        
        self.rss_table.add_global_secondary_index(
            index_name="StatusIndex",
            partition_key=dynamodb.Attribute(name="status", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="dateAdded", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL
        )

        # DynamoDB Table: FeedConfigurations
        # Partition Key: feed_id (String)
        self.config_table = dynamodb.Table(
            self, "FeedConfigurations",
            partition_key=dynamodb.Attribute(name="feed_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN
        )

        # Lambda Layer? (We use DockerImage so no layer needed presumably, or baking it in)
        
        # 1. Fetch Feed Function
        self.fetch_function = _lambda.DockerImageFunction(
            self, "FetchFeedFunction",
            code=_lambda.DockerImageCode.from_image_asset(
                "../publishfeed",
                cmd=["lambda_fetch.handler"]
            ),
            timeout=Duration.minutes(5),
            memory_size=512,
            log_retention=logs.RetentionDays.ONE_WEEK,
            environment={
                "RSS_TABLE_NAME": self.rss_table.table_name,
                "CONFIG_TABLE_NAME": self.config_table.table_name
            }
        )

        # 2. Publish Feed Function
        self.publish_function = _lambda.DockerImageFunction(
            self, "PublishFeedFunction",
            code=_lambda.DockerImageCode.from_image_asset(
                "../publishfeed",
                cmd=["lambda_publish.handler"]
            ),
            timeout=Duration.minutes(3),
            memory_size=2048,
            log_retention=logs.RetentionDays.ONE_WEEK,
            environment={
                "RSS_TABLE_NAME": self.rss_table.table_name,
                "CONFIG_TABLE_NAME": self.config_table.table_name,
                # POST_MAX_LENGTH etc defined in config.py in the image
            }
        )

        # Grant Permissions
        self.rss_table.grant_read_write_data(self.fetch_function)
        self.config_table.grant_read_data(self.fetch_function)
        
        self.rss_table.grant_read_write_data(self.publish_function)
        self.config_table.grant_read_data(self.publish_function)
        
        # Grant SSM Permissions (Broad grant for now or specific path?)
        # We need to grant access to /rss-feed/*
        # Since we don't know the exact ARNs of parameters yet (dynamic), we grant on the path structure.
        # Ideally we construct ARN.
        # simpler: grant_read(parameter) but we don't have the parameter construct here.
        # We grant permission to get parameters by path.
        
        # Manually create policy statement for SSM
        from aws_cdk import aws_iam as iam
        ssm_policy = iam.PolicyStatement(
            actions=["ssm:GetParameter", "ssm:GetParameters"],
            resources=["arn:aws:ssm:*:*:parameter/rss-feed/*"]
        )
        self.publish_function.add_to_role_policy(ssm_policy)


        # Scheduler
        # 1. Fetch Daily
        rule_fetch = events.Rule(
            self, "RuleFetchDaily",
            schedule=events.Schedule.rate(Duration.days(1))
        )
        rule_fetch.add_target(targets.LambdaFunction(self.fetch_function))

        # 2. Publish Every 2 Hours
        rule_publish = events.Rule(
            self, "RulePublishEvery2Hours",
            schedule=events.Schedule.rate(Duration.hours(2))
        )
        rule_publish.add_target(targets.LambdaFunction(self.publish_function))

        # Alerting: SNS Topic + Email Subscription (configured via CDK context `alert_email`)
        self.alerts_topic = sns.Topic(
            self, "ErrorAlertsTopic",
            display_name="PublishFeed Error Alerts",
        )

        alert_email = self.node.try_get_context("alert_email")
        if alert_email:
            self.alerts_topic.add_subscription(
                sns_subscriptions.EmailSubscription(alert_email)
            )

        sns_action = cloudwatch_actions.SnsAction(self.alerts_topic)

        # Metric Filter & Alarm for caught LLM summarization errors in PublishFeedFunction
        logs.MetricFilter(
            self, "LLMSummarizationErrorMetricFilter",
            log_group=self.publish_function.log_group,
            metric_namespace="PublishFeed",
            metric_name="LLMSummarizationErrors",
            filter_pattern=logs.FilterPattern.literal('"LLM_SUMMARIZATION_ERROR"'),
            metric_value="1",
        )

        llm_error_alarm = cloudwatch.Alarm(
            self, "LLMSummarizationErrorAlarm",
            alarm_description="Triggers when LLM summarization fails in PublishFeedFunction.",
            metric=cloudwatch.Metric(
                namespace="PublishFeed",
                metric_name="LLMSummarizationErrors",
                statistic="Sum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        llm_error_alarm.add_alarm_action(sns_action)

        # Alarms for unhandled Lambda execution errors
        for alarm_id, description, fn in [
            (
                "PublishFunctionErrorAlarm",
                "Triggers on unhandled errors in PublishFeedFunction.",
                self.publish_function,
            ),
            (
                "FetchFunctionErrorAlarm",
                "Triggers on unhandled errors in FetchFeedFunction.",
                self.fetch_function,
            ),
        ]:
            alarm = cloudwatch.Alarm(
                self, alarm_id,
                alarm_description=description,
                metric=fn.metric_errors(
                    period=Duration.minutes(5),
                    statistic="Sum",
                ),
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            alarm.add_alarm_action(sns_action)

        CfnOutput(
            self, "ErrorAlertsTopicArn",
            value=self.alerts_topic.topic_arn,
            description="SNS topic ARN for CloudWatch error alerts",
        )
