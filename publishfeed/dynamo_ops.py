import logging
import os
import random
from datetime import date, datetime
from email.utils import parsedate_to_datetime
import boto3
from boto3.dynamodb.conditions import Key, Attr


def _parse_date(value):
    """Parse an ISO-8601 or RFC-2822 date/datetime into a datetime.date, or None."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    try:
        return datetime.fromisoformat(raw.replace('Z', '+00:00')).date()
    except ValueError:
        try:
            return parsedate_to_datetime(raw).date()
        except (TypeError, ValueError):
            return None

class DynamoDBOps:
    def __init__(self):
        self.dynamodb = boto3.resource('dynamodb')
        self.rss_table_name = os.environ.get('RSS_TABLE_NAME', 'RSSContent')
        self.config_table_name = os.environ.get('CONFIG_TABLE_NAME', 'FeedConfigurations')
        self.rss_table = self.dynamodb.Table(self.rss_table_name)
        self.config_table = self.dynamodb.Table(self.config_table_name)

    def batch_write_rss_items(self, items):
        """
        Write multiple RSS items to the database.
        Items should be a list of dicts.
        """
        if not items:
            return
            
        print(f"DynamoDB: Writing batch of {len(items)} items...")
        try:
            with self.rss_table.batch_writer() as batch:
                for item in items:
                    # Ensure status is set
                    if 'status' not in item:
                        item['status'] = 'unpublished'
                    batch.put_item(Item=item)
            print("DynamoDB: Batch write successful")
        except Exception as e:
            print(f"DynamoDB: Error in batch_write_rss_items: {e}")

    def check_rss_item_exists(self, url):
        """
        Check if an RSS item already exists by URL.
        """
        try:
            response = self.rss_table.get_item(Key={'url': url})
            exists = 'Item' in response
            # print(f"DynamoDB: Check exists {url} -> {exists}") # Verbose
            return exists
        except Exception as e:
            print(f"DynamoDB: Error checking item existence {url}: {e}")
            return False

    def get_random_unpublished_item(self, min_date=None):
        """
        Get a random unpublished item using the GSI StatusIndex.
        If min_date is provided (YYYY-MM-DD), filter items on or after that date.
        """
        min_date_obj = None
        if min_date:
            min_date_obj = _parse_date(min_date)
            if min_date_obj is None:
                logging.warning("Invalid min_date %r; ignoring date filter.", min_date)

        key_condition = Key('status').eq('unpublished')
        if min_date_obj:
            key_condition = key_condition & Key('dateAdded').gte(min_date_obj.isoformat())

        valid_items = []
        query_kwargs = {
            'IndexName': 'StatusIndex',
            'KeyConditionExpression': key_condition,
            'Limit': 50,  # limit to avoid scanning too many items
        }

        while True:
            response = self.rss_table.query(**query_kwargs)
            items = response.get('Items', [])
            if min_date_obj:
                for item in items:
                    item_date = _parse_date(item.get('dateAdded'))
                    if item_date is not None and item_date >= min_date_obj:
                        valid_items.append(item)
            else:
                valid_items.extend(items)

            last_key = response.get('LastEvaluatedKey')
            if len(valid_items) >= 50 or not last_key:
                break
            query_kwargs['ExclusiveStartKey'] = last_key

        if not valid_items:
            return None
        return random.choice(valid_items)

    def mark_as_published(self, url):
        """
        Update the status of an item to published and clear feed_content.
        """
        self.rss_table.update_item(
            Key={'url': url},
            UpdateExpression="SET #s = :s REMOVE feed_content",
            ExpressionAttributeNames={'#s': 'status'},
            ExpressionAttributeValues={':s': 'published'}
        )

    def get_feed_config(self, feed_id):
        """
        Get configuration for a specific feed.
        """
        response = self.config_table.get_item(Key={'feed_id': feed_id})
        return response.get('Item')
