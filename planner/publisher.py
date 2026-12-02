"""Publish grid.plan.v1 events. Kafka in cluster mode, a log line in fixture/dev mode."""
import json
import logging

from planner.events import TOPIC, validate

log = logging.getLogger('planner.publisher')
FLUSH_S = 5.0


class PublishError(RuntimeError):
    pass


def encode(event):
    validate(event)
    return json.dumps(event, allow_nan=False, separators=(',', ':')).encode()


class KafkaPublisher:
    def __init__(self, bootstrap, prefix, producer=None):
        if producer is None:
            from confluent_kafka import Producer
            producer = Producer({'bootstrap.servers': bootstrap, 'client.id': 'planner',
                                 'enable.idempotence': True, 'acks': 'all', 'linger.ms': 5,
                                 'request.timeout.ms': 3000, 'delivery.timeout.ms': 5000,
                                 'allow.auto.create.topics': False})
        self.producer, self.topic = producer, prefix + TOPIC

    def publish(self, event):
        """Synchronous: returns once the broker acknowledged, raises PublishError otherwise."""
        raw, errors = encode(event), []
        try:
            self.producer.produce(self.topic, key=event['payload']['transformer_id'].encode(), value=raw,
                                  headers=[('correlation_id', event['correlation_id'].encode()), ('causation_id', b'')],
                                  on_delivery=lambda error, message: errors.append(error) if error else None)
            remaining = self.producer.flush(FLUSH_S)
        except Exception as error:      # BufferError, KafkaException, ...: any producer failure fails the publish
            raise PublishError(f'Kafka produce failed: {type(error).__name__}') from error
        if remaining or errors:
            raise PublishError('Kafka delivery not acknowledged within 5 s' if remaining else f'Kafka delivery failed: {errors[0]}')
        log.info('published %s for plan %s', event['event_type'], event['payload']['plan_id'])


class LogPublisher:
    """Fixture/dev mode: validates and logs, keeps the last events for inspection."""
    kind = 'log'

    def __init__(self):
        self.sent = []

    def publish(self, event):
        encode(event)
        self.sent = (self.sent + [event])[-100:]
        log.info('fixture publish %s %s for %s', event['event_type'], event['payload']['plan_id'],
                 event['payload']['transformer_id'])
