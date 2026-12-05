import logging
import os
import boto3
from helpers import RSSContentHelper

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def handler(event, context):
    dynamodb = boto3.resource('dynamodb')
    config_table_name = os.environ.get('CONFIG_TABLE_NAME', 'FeedConfigurations')
    config_table = dynamodb.Table(config_table_name)
    
    response = config_table.scan()
    feeds = response.get('Items', [])
    
    logger.info("Found %d feeds to process.", len(feeds))

    for feed in feeds:
        feed_id = feed['feed_id']
        logger.info("Publishing feed: %s", feed_id)
        try:
            helper = RSSContentHelper(feed_id)
            helper.tweet_rsscontent()
        except Exception as e:
            logger.error("Error publishing feed %s: %s", feed_id, e, exc_info=True)
        
    return {"statusCode": 200, "body": "Publish complete"}
