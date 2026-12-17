# app/infrastructure/messaging.py
"""Подключение к проектному vhost RabbitMQ и подтверждаемая публикация."""

from uuid import UUID

import aio_pika

from app.settings import Settings

QUEUE_NAME = "procurement.price-import.v1"
PRICING_QUEUE = "procurement.spec-pricing.v1"


def destination(kind: str) -> str:
    """Резервируем независимый канал расчёта, когда идёт длительный импорт."""
    return PRICING_QUEUE if kind == "spec_pricing" else QUEUE_NAME


async def connect(settings: Settings):
    return await aio_pika.connect(
        host=settings.rabbitmq_host,
        port=settings.rabbitmq_port,
        virtualhost=settings.rabbitmq_vhost,
        login=settings.rabbitmq_user,
        password=settings.rabbitmq_password.get_secret_value(),
        timeout=8,
    )


async def check(settings: Settings, *, require_consumer: bool = False) -> None:
    connection = await connect(settings)
    async with connection:
        channel = await connection.channel()
        for name in (QUEUE_NAME, PRICING_QUEUE):
            queue = await channel.declare_queue(name, durable=True)
            if require_consumer and not queue.declaration_result.consumer_count:
                raise RuntimeError(f"В проектной очереди {name} нет обработчика")


async def publish(channel, ident: UUID, kind: str) -> None:
    await channel.default_exchange.publish(
        aio_pika.Message(
            str(ident).encode("ascii"),
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=str(ident),
        ),
        routing_key=destination(kind),
        mandatory=True,
        timeout=8,
    )
