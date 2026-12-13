from celery import shared_task
from django.core.files.base import ContentFile
from django.template.loader import render_to_string
from weasyprint import HTML

from navi_backend.core.logging import get_logger
from navi_backend.notifications.tasks import send_invoice_email
from navi_backend.orders.models import Order
from navi_backend.orders.services.abandoned_order_service import (
    cancel_abandoned_reward_orders,
)
from navi_backend.orders.services.refund_order_service import RefundError
from navi_backend.orders.services.refund_order_service import RefundOrderService
from navi_backend.payments.models import Invoice

logger = get_logger(__name__)


@shared_task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=5)
def create_order_invoice(self, order_id):
    logger.info("order_invoice_create_started", order_id=order_id)
    if order_id is None:
        logger.error("order_invoice_missing_order_id")
        msg = "order_id cannot be None"
        raise ValueError(msg)

    order = (
        Order.objects.select_related("user", "navi_port", "payment")
        .prefetch_related(
            "items__menu_item",
            "items__customizations__customization",
            "reward_redemptions__reward",
        )
        .get(id=order_id)
    )

    invoice, _ = Invoice.objects.get_or_create(
        order=order,
        defaults={"created_by": order.created_by, "updated_by": order.updated_by},
    )

    logger.info("order_invoice_created", invoice_id=invoice.id, order_id=order.id)

    html = render_to_string(
        "invoices/order_pdf.html",
        context={"order": order, "invoice": invoice},
    )
    pdf_bytes = HTML(string=html).write_pdf()

    invoice.pdf.save(
        f"invoice-{invoice.reference_number}-order-{order.id}",
        ContentFile(pdf_bytes),
        save=True,
    )

    send_invoice_email.apply_async(args=[order.user.id, invoice.id])


@shared_task
def cancel_abandoned_reward_orders_task():
    """Every few minutes (celery-beat): free points stuck in unpaid checkouts."""
    cancelled = cancel_abandoned_reward_orders()
    logger.info("abandoned_reward_orders_cancelled", count=cancelled)
    return cancelled


@shared_task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=8)
def refund_order(self, order_id, reason):
    """Retry a refund that failed inline (e.g. Stripe was unreachable).

    Safe to re-run: the Stripe call reuses the order's refund idempotency key,
    and an already-refunded order is a no-op.
    """
    try:
        RefundOrderService.refund(order_id, reason, notify=False)
    except RefundError as exc:
        logger.info(
            "order_refund_retry_skipped", order_id=order_id, reason=type(exc).__name__
        )
