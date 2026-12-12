import uuid
import json
import stripe
import requests
import logging
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.views.decorators.csrf import csrf_exempt
from django.shortcuts import redirect, render, get_object_or_404
from django.http import Http404, HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from shop.models import Commande, LigneCommande, OrderCancellation
from shop.inventory import (
    StockUnavailable,
    release_order_stock,
    reserve_order_stock,
    stock_reservation_timeout_seconds,
)
from shop.services import (
    SQLiteLockRetryExhausted,
    execute_with_sqlite_lock_retry,
    finalize_paid_order,
)
from .donations import donations_are_available
from .forms import DONATION_FORM_SESSION_KEY, DonationCheckoutForm
from .models import DonationPaymentAttempt, Payment
from .money import minor_amount as _minor_amount
from .subscriptions import (
    SubscriptionPortalProviderError,
    SubscriptionPortalUnavailable,
    SubscriptionWebhookMismatch,
    SubscriptionWebhookRetry,
    create_subscription_portal_session,
    process_subscription_event,
)
from .refunds import (
    REFUND_EVENT_TYPES,
    RefundMismatch,
    RefundWebhookRetry,
    process_refund_event,
)

# --- LOGGING ---
logger = logging.getLogger(__name__)

# --- STRIPE ---
stripe.api_key = settings.STRIPE_SECRET_KEY
STRIPE_ORDER_CANCEL_TOKEN_SALT = "payments.stripe-order-cancel"


def _with_shipping_requirement(queryset):
    """Keep orders that may be paid: address present, or digital-only."""
    return queryset.annotate(
        has_physical_line=Exists(
            LigneCommande.objects.filter(
                commande_id=OuterRef("pk"),
                fichier_nom_stockage_snapshot="",
            )
        )
    ).filter(Q(adresse__isnull=False) | Q(has_physical_line=False))


# ================================================================
# CHOIX / RÉCAPITULATIF AVANT PAIEMENT
# ================================================================
@login_required
def choice(request, order_id=None):
    """Page de choix avant paiement"""
    if order_id is None:
        return redirect("shop:checkout")

    commande = get_object_or_404(
        _with_shipping_requirement(
            Commande.objects.filter(lignes__isnull=False).distinct()
        ),
        id=order_id,
        client=request.user,
        payment_status__in=("PENDING", "PROCESSING", "FAILED", "CANCELED"),
        cancellation__isnull=True,
        total__gt=0,
    )

    return render(request, "payments/choice.html", {
        "commande": commande,
        "stripe_available": getattr(settings, "STRIPE_ENABLED", False) is True,
        "cinetpay_available": getattr(settings, "CINETPAY_ENABLED", False) is True,
    })


def _get_payable_order(request, order_id):
    return get_object_or_404(
        _with_shipping_requirement(
            Commande.objects.filter(lignes__isnull=False).distinct()
        ),
        id=order_id,
        client=request.user,
        payment_status="PENDING",
        cancellation__isnull=True,
        total__gt=0,
    )


def _stripe_order_cancel_url(request, commande, payment):
    token = signing.dumps(
        {
            "order_id": commande.pk,
            "payment_id": payment.pk,
            "user_id": commande.client_id,
        },
        salt=STRIPE_ORDER_CANCEL_TOKEN_SALT,
        compress=True,
    )
    path = reverse("payments:cancel")
    return request.build_absolute_uri(f"{path}?{urlencode({'order_context': token})}")


def _stripe_cancel_order_for_request(request):
    token = request.GET.get("order_context", "")
    if not token or not request.user.is_authenticated:
        return None
    try:
        payload = signing.loads(token, salt=STRIPE_ORDER_CANCEL_TOKEN_SALT)
        order_id = int(payload["order_id"])
        payment_id = int(payload["payment_id"])
        user_id = int(payload["user_id"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None
    if user_id != request.user.pk:
        return None

    payment = (
        Payment.objects.select_related(
            "commande",
            "commande__cancellation",
            "commande__receipt",
        )
        .filter(
            pk=payment_id,
            commande_id=order_id,
            commande__client=request.user,
            channel="STRIPE",
        )
        .first()
    )
    return payment.commande if payment is not None else None


class PaymentChannelConflict(Exception):
    pass


class PaymentInitializationInProgress(Exception):
    pass


class PaymentResolutionRequired(Exception):
    def __init__(self, payment_id):
        self.payment_id = payment_id


class OrderAlreadyPaid(Exception):
    pass


class PaymentAmountTooLow(Exception):
    def __init__(self, amount, currency, minimum):
        self.amount = amount
        self.currency = currency
        self.minimum = minimum


def _minimum_payment_amount(currency):
    configured = getattr(settings, "PAYMENT_MINIMUM_AMOUNTS", {})
    defaults = {"EUR": "0.50", "USD": "0.50", "XOF": "500"}
    value = configured.get(currency.upper(), defaults.get(currency.upper()))
    if value is None:
        raise ValueError(_("Aucun montant minimum configuré pour %(currency)s.") % {"currency": currency.upper()})
    minimum = Decimal(str(value))
    if minimum <= 0:
        raise ValueError(_("Le minimum configuré pour %(currency)s doit être positif.") % {"currency": currency.upper()})
    return minimum


def _validate_order_payment_amount(commande):
    currency = commande.currency.upper()
    amount = Decimal(str(commande.total))
    # Valide aussi la précision monétaire, notamment l'absence de fraction XOF.
    _minor_amount(amount, currency)
    minimum = _minimum_payment_amount(currency)
    if amount < minimum:
        raise PaymentAmountTooLow(amount, currency, minimum)


def _payment_amount_error_response(request, order_id, exc):
    messages.error(
        request,
        _("Le montant minimum de paiement est de %(minimum)s %(currency)s. Le total actuel est de %(amount)s %(currency)s.")
        % {"minimum": exc.minimum, "amount": exc.amount, "currency": exc.currency},
    )
    return redirect("payments:choice", order_id=order_id)


def _payment_timeout_seconds():
    return stock_reservation_timeout_seconds()


def _processing_expiration_cutoff():
    """Return the cutoff after which an unfinished provider attempt is abandoned."""
    return timezone.now() - timedelta(seconds=_payment_timeout_seconds())


def _lock_order_then_payment(payment_id):
    """Lock payment state in the global Commande -> Payment order."""
    commande_id = Payment.objects.only("commande_id").get(pk=payment_id).commande_id
    commande = Commande.objects.select_for_update().get(pk=commande_id)
    payment = Payment.objects.select_for_update().get(
        pk=payment_id,
        commande_id=commande.id,
    )
    return commande, payment


def _reserve_payment(request, order_id, channel):
    """Reserve one provider attempt for an order.

    PENDING/FAILED/CANCELED -> PROCESSING creates a fresh Payment. A recent
    PROCESSING attempt is reused for the same provider and blocks every other
    provider. An expired PROCESSING attempt becomes CANCELED before a fresh
    Payment is created. SUCCESS is terminal and can never be reserved again.
    """
    def reserve_once():
        with transaction.atomic():
            # PostgreSQL rejects SELECT DISTINCT ... FOR UPDATE and cannot
            # lock the nullable side of an outer join. EXISTS keeps both
            # related-state checks out of the locked Commande relation.
            locked_orders = (
                Commande.objects.select_for_update(of=("self",))
                .annotate(
                    has_order_lines=Exists(
                        LigneCommande.objects.filter(commande_id=OuterRef("pk"))
                    ),
                    has_cancellation=Exists(
                        OrderCancellation.objects.filter(commande_id=OuterRef("pk"))
                    ),
                    has_physical_line=Exists(
                        LigneCommande.objects.filter(
                            commande_id=OuterRef("pk"),
                            fichier_nom_stockage_snapshot="",
                        )
                    ),
                )
                .filter(
                    client=request.user,
                    has_order_lines=True,
                    has_cancellation=False,
                    payment_status__in=(
                        "PENDING",
                        "PROCESSING",
                        "FAILED",
                        "CANCELED",
                    ),
                    total__gt=0,
                )
                .filter(
                    Q(adresse__isnull=False) | Q(has_physical_line=False)
                )
            )
            commande = get_object_or_404(
                locked_orders,
                id=order_id,
            )
            _validate_order_payment_amount(commande)
            active = Payment.objects.select_for_update().filter(
                commande=commande,
                status="PROCESSING",
            ).first()
            if active:
                if active.updated_at > _processing_expiration_cutoff():
                    if active.channel != channel:
                        raise PaymentChannelConflict
                    reserve_order_stock(commande.id)
                    return commande, active

                raise PaymentResolutionRequired(active.id)
            if commande.payment_status == "PROCESSING":
                raise PaymentChannelConflict

            reserve_order_stock(commande.id)
            local_reference = f"pending_{uuid.uuid4().hex}"
            payment = Payment.objects.create(
                commande=commande,
                montant=commande.total,
                devise=commande.currency.upper(),
                transaction_id=local_reference,
                channel=channel,
                status="PROCESSING",
            )
            commande.payment_status = "PROCESSING"
            commande.payment_channel = channel
            commande.transaction_id = local_reference
            commande.save(update_fields=[
                "payment_status",
                "payment_channel",
                "transaction_id",
            ])
            return commande, payment

    for _attempt in range(2):
        try:
            return execute_with_sqlite_lock_retry(reserve_once)
        except PaymentResolutionRequired as exc:
            outcome = _resolve_expired_payment(exc.payment_id)
            if outcome == "SUCCESS":
                raise OrderAlreadyPaid
            if outcome != "TERMINAL":
                raise PaymentChannelConflict
        except IntegrityError:
            active = Payment.objects.select_related("commande").filter(
                commande_id=order_id,
                commande__client=request.user,
                status="PROCESSING",
            ).first()
            if not active:
                raise
            if active.channel != channel:
                raise PaymentChannelConflict
            reserve_order_stock(active.commande_id)
            return active.commande, active
    raise PaymentChannelConflict


def _store_provider_checkout_once(payment_id, provider_reference, checkout_url):
    with transaction.atomic():
        commande, payment = _lock_order_then_payment(payment_id)
        if payment.status != "PROCESSING":
            return payment
        if not payment.transaction_id.startswith("pending_"):
            if payment.transaction_id != provider_reference:
                raise PaymentChannelConflict
            if checkout_url and not payment.checkout_url:
                payment.checkout_url = checkout_url
                payment.save(update_fields=["checkout_url", "updated_at"])
            return payment

        payment.transaction_id = provider_reference
        payment.checkout_url = checkout_url
        payment.save(update_fields=["transaction_id", "checkout_url", "updated_at"])
        commande.transaction_id = provider_reference
        commande.save(update_fields=["transaction_id"])
        return payment


def _store_provider_checkout(payment_id, provider_reference, checkout_url):
    return execute_with_sqlite_lock_retry(
        lambda: _store_provider_checkout_once(
            payment_id,
            provider_reference,
            checkout_url,
        )
    )


def _confirm_payment_once(payment_id, raw_response):
    with transaction.atomic():
        commande, payment = _lock_order_then_payment(payment_id)
        cancellation = (
            OrderCancellation.objects.select_for_update()
            .filter(commande=commande)
            .first()
        )
        if cancellation is not None:
            if cancellation.late_payment_detected_at is None:
                cancellation.late_payment_detected_at = timezone.now()
                cancellation.save(update_fields=["late_payment_detected_at"])
            if payment.status != "SUCCESS" and payment.status != "CANCELED":
                payment.status = "CANCELED"
                payment.save(update_fields=["status", "updated_at"])
            return payment
        if payment.status == "SUCCESS":
            finalize_paid_order(commande.id)
            return payment
        if payment.status != "PROCESSING":
            raise PaymentChannelConflict

        finalize_paid_order(commande.id)
        payment.status = "SUCCESS"
        payment.raw_response = raw_response
        payment.save(update_fields=["status", "raw_response", "updated_at"])
        return payment


def _confirm_payment(payment_id, raw_response):
    return execute_with_sqlite_lock_retry(
        lambda: _confirm_payment_once(payment_id, raw_response)
    )


def _fail_payment_once(payment_id, raw_response):
    with transaction.atomic():
        commande, payment = _lock_order_then_payment(payment_id)
        if payment.status == "SUCCESS":
            return payment
        if payment.status in ("FAILED", "CANCELED"):
            release_order_stock(commande.id)
            return payment
        payment.status = "FAILED"
        payment.raw_response = raw_response
        payment.save(update_fields=["status", "raw_response", "updated_at"])
        release_order_stock(commande.id)
        if (
            commande.payment_status == "PROCESSING"
            and commande.transaction_id == payment.transaction_id
            and commande.payment_channel == payment.channel
        ):
            commande.payment_status = "FAILED"
            commande.save(update_fields=["payment_status"])
        return payment


def _fail_payment(payment_id, raw_response):
    return execute_with_sqlite_lock_retry(
        lambda: _fail_payment_once(payment_id, raw_response)
    )


def _cancel_payment_once(payment_id, raw_response):
    with transaction.atomic():
        commande, payment = _lock_order_then_payment(payment_id)
        if payment.status == "SUCCESS":
            return "SUCCESS"
        if payment.status in ("FAILED", "CANCELED"):
            release_order_stock(commande.id)
            return "TERMINAL"
        if payment.status != "PROCESSING":
            return "ACTIVE"

        payment.status = "CANCELED"
        payment.raw_response = raw_response
        payment.save(update_fields=["status", "raw_response", "updated_at"])
        release_order_stock(commande.id)
        if (
            commande.payment_status == "PROCESSING"
            and commande.transaction_id == payment.transaction_id
            and commande.payment_channel == payment.channel
        ):
            commande.payment_status = "CANCELED"
            commande.save(update_fields=["payment_status"])
        return "TERMINAL"


def _cancel_payment(payment_id, raw_response):
    return execute_with_sqlite_lock_retry(
        lambda: _cancel_payment_once(payment_id, raw_response)
    )


# ================================================================
# STRIPE : DON
# ================================================================
@login_required
@require_POST
def create_donation_checkout(request):
    if not donations_are_available():
        messages.info(
            request,
            _(
                "Les dons sont temporairement indisponibles. "
                "Merci pour votre compréhension."
            ),
        )
        return redirect("monetization:don")

    form = DonationCheckoutForm(request.POST)
    if not form.is_valid():
        request.session[DONATION_FORM_SESSION_KEY] = {
            "amount": request.POST.get("amount", ""),
        }
        messages.error(
            request,
            _(
                "Saisissez un montant de don valide d’au moins 1 EUR, "
                "avec au maximum deux décimales."
            ),
        )
        return redirect("monetization:don")

    attempt = DonationPaymentAttempt.objects.create(
        utilisateur=request.user,
        montant=form.cleaned_data["amount"],
        devise="EUR",
        status="PROCESSING",
    )

    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            payment_method_types=["card"],
            line_items=[{
                "price_data": {
                    "currency": attempt.devise.lower(),
                    "product_data": {"name": f"Don {request.user.email}"},
                    "unit_amount": _minor_amount(
                        attempt.montant,
                        attempt.devise,
                    ),
                },
                "quantity": 1,
            }],
            success_url=request.build_absolute_uri(
                f'{reverse("payments:success")}?payment_kind=donation'
            ),
            cancel_url=request.build_absolute_uri(reverse("payments:cancel")),
            customer_email=request.user.email or None,
            metadata={
                "payment_kind": "donation",
                "donation_attempt_id": str(attempt.id),
                "user_id": str(attempt.utilisateur_id),
            },
            idempotency_key=str(attempt.idempotency_key),
        )
        attempt.stripe_session_id = session.id
        attempt.checkout_url = session.url
        attempt.save(
            update_fields=["stripe_session_id", "checkout_url", "updated_at"]
        )
        return redirect(attempt.checkout_url, code=303)
    except Exception as exc:
        attempt.status = "FAILED"
        attempt.raw_response = {
            "stage": "initialization",
            "error_type": type(exc).__name__,
        }
        attempt.save(update_fields=["status", "raw_response", "updated_at"])
        logger.exception("Erreur Stripe donation")
        return redirect("payments:cancel")


# ================================================================
# STRIPE : ABONNEMENT
# ================================================================
@login_required
def create_subscription_checkout(request):
    """Conserve l'ancienne route sans permettre de souscription non suivie."""
    messages.info(
        request,
        _(
            "L’activation sécurisée de l’abonnement %(subscription)s sera "
            "disponible après intégration complète du paiement récurrent."
        )
        % {"subscription": "Premium"},
    )
    return redirect("monetization:abonnements")


@login_required
@require_POST
def subscription_portal(request):
    """Open Stripe's hosted Portal without trusting browser identifiers."""
    try:
        portal_url = create_subscription_portal_session(request)
    except SubscriptionPortalUnavailable:
        messages.info(
            request,
            _(
                "La gestion en ligne de votre abonnement n’est pas disponible "
                "pour le moment."
            ),
        )
    except SubscriptionPortalProviderError:
        messages.error(
            request,
            _(
                "Le portail de gestion Stripe est temporairement indisponible. "
                "Veuillez réessayer ultérieurement."
            ),
        )
    else:
        return redirect(portal_url)
    return redirect("monetization:abonnements")


# ================================================================
# STRIPE : COMMANDE
# ================================================================
@login_required
@require_POST
def stripe_checkout(request, order_id):
    """Paiement d’une commande avec Stripe"""
    try:
        commande, payment = _reserve_payment(request, order_id, "STRIPE")
        if payment.checkout_url:
            return redirect(payment.checkout_url, code=303)

        montant = Decimal(str(commande.total))
        currency = commande.currency.lower()

        session = stripe.checkout.Session.create(
            mode="payment",
            payment_method_types=["card"],
            line_items=[{
                "price_data": {
                    "currency": currency,
                    "product_data": {"name": f"Commande #{commande.id}"},
                    "unit_amount": _minor_amount(montant, currency),
                },
                "quantity": 1,
            }],
            success_url=request.build_absolute_uri(reverse("payments:success")),
            cancel_url=_stripe_order_cancel_url(request, commande, payment),
            customer_email=request.user.email or None,
            metadata={
                "commande_id": str(commande.id),
                "user_id": str(request.user.id),
                "payment_id": str(payment.id),
            },
            expires_at=int(timezone.now().timestamp()) + _payment_timeout_seconds(),
            idempotency_key=str(payment.idempotency_key),
        )
        payment = _store_provider_checkout(payment.id, session.id, session.url)
        return redirect(payment.checkout_url, code=303)
    except PaymentChannelConflict:
        return HttpResponse(_("Une autre tentative de paiement est déjà active."), status=409)
    except OrderAlreadyPaid:
        return redirect("payments:success")
    except PaymentAmountTooLow as exc:
        return _payment_amount_error_response(request, order_id, exc)
    except StockUnavailable as exc:
        return HttpResponse(
            _("Stock insuffisant : %(available)s disponible(s).")
            % {"available": exc.available},
            status=409,
        )
    except SQLiteLockRetryExhausted:
        return HttpResponse("RETRY", status=409)
    except Http404:
        raise
    except Exception:
        logger.exception("Erreur Stripe commande")
        return redirect("payments:cancel")


# ================================================================
# MOBILE MONEY
# ================================================================
@login_required
@require_POST
def mobile_money_checkout(request, order_id):
    """Paiement via API Mobile Money"""
    commande = _get_payable_order(request, order_id)

    payload = {
        "invoice": {
            "total_amount": str(Decimal(str(commande.total))),
            "description": f"Commande #{commande.id}"
        },
        "store": {
            "name": "Ma Boutique",
            "website_url": "https://maboutique.com"
        },
        "actions": {
            "cancel_url": request.build_absolute_uri(reverse("payments:cancel")),
            "return_url": request.build_absolute_uri(reverse("payments:success"))
        }
    }

    headers = {
        "Content-Type": "application/json",
        "ApiKey": settings.MOBILE_MONEY_API_KEY,
        "ApiSecret": settings.MOBILE_MONEY_SECRET_KEY,
    }

    try:
        r = requests.post(settings.MOBILE_MONEY_BASE_URL, json=payload, headers=headers, timeout=30)
        data = r.json()
    except Exception:
        logger.exception("Erreur Mobile Money")
        return render(
            request,
            "payments/error.html",
            {"language_switch_next": reverse("payments:failure")},
        )

    payment_url = data.get("invoice_url") or data.get("payment_url")
    if payment_url:
        return redirect(payment_url)

    return render(
        request,
        "payments/error.html",
        {"language_switch_next": reverse("payments:failure")},
    )


# ================================================================
# CINETPAY
# ================================================================
CINETPAY_HEADERS = {"Content-Type": "application/json"}


def _abs_url(name, request):
    return request.build_absolute_uri(reverse(name))


def _cinetpay_payload(commande, payment, request, channel="MOBILE_MONEY"):
    return {
        "amount": str(Decimal(str(commande.total))),
        "currency": commande.currency,
        "apikey": settings.CINETPAY_API_KEY,
        "site_id": settings.CINETPAY_SITE_ID,
        "transaction_id": payment.transaction_id,
        "description": f"Commande #{commande.id}",
        "notify_url": _abs_url("payments:cinetpay_ipn", request),
        "return_url": _abs_url("payments:cinetpay_return", request),
        "cancel_url": _abs_url("payments:cinetpay_cancel", request),
        "channels": channel,
    }


def _claim_cinetpay_initialization_once(payment_id):
    """Atomically claim the single allowed CinetPay network initialization."""
    claim_token = uuid.uuid4()
    now = timezone.now()
    stale_before = now - timedelta(seconds=120)
    claimed = Payment.objects.filter(
        pk=payment_id,
        channel="CINETPAY",
        status="PROCESSING",
        checkout_url="",
    ).filter(
        Q(initialization_token__isnull=True)
        | Q(initialization_started_at__lt=stale_before)
    ).update(
        initialization_token=claim_token,
        initialization_started_at=now,
    )
    return claim_token if claimed else None


def _claim_cinetpay_initialization(payment_id):
    return execute_with_sqlite_lock_retry(
        lambda: _claim_cinetpay_initialization_once(payment_id)
    )


def _release_cinetpay_initialization(payment_id, claim_token):
    return execute_with_sqlite_lock_retry(
        lambda: Payment.objects.filter(
            pk=payment_id,
            initialization_token=claim_token,
            checkout_url="",
        ).update(initialization_token=None, initialization_started_at=None)
    )


def _complete_cinetpay_initialization_once(payment_id, claim_token, checkout_url):
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        if payment.checkout_url:
            return payment
        if payment.initialization_token != claim_token:
            raise PaymentInitializationInProgress
        payment.checkout_url = checkout_url
        payment.initialization_token = None
        payment.initialization_started_at = None
        payment.save(update_fields=[
            "checkout_url",
            "initialization_token",
            "initialization_started_at",
            "updated_at",
        ])
        return payment


def _complete_cinetpay_initialization(payment_id, claim_token, checkout_url):
    return execute_with_sqlite_lock_retry(
        lambda: _complete_cinetpay_initialization_once(
            payment_id,
            claim_token,
            checkout_url,
        )
    )


@login_required
@require_POST
def cinetpay_create_payment(request, order_id):
    channel = request.POST.get("channel", "MOBILE_MONEY").upper()
    if channel not in ("MOBILE_MONEY", "CARD"):
        channel = "MOBILE_MONEY"

    claim_token = None
    payment = None
    try:
        commande, payment = _reserve_payment(request, order_id, "CINETPAY")
        if payment.checkout_url:
            return redirect(payment.checkout_url)

        if payment.transaction_id.startswith("pending_"):
            cinetpay_reference = payment.transaction_id.removeprefix("pending_")
            payment = _store_provider_checkout(
                payment.id,
                cinetpay_reference,
                "",
            )
        claim_token = _claim_cinetpay_initialization(payment.id)
        if claim_token is None:
            payment.refresh_from_db(fields=["checkout_url"])
            if payment.checkout_url:
                return redirect(payment.checkout_url)
            raise PaymentInitializationInProgress
        payload = _cinetpay_payload(commande, payment, request, channel=channel)
        r = requests.post(
            f"{settings.CINETPAY_BASE_URL}/payment",
            json=payload,
            headers=CINETPAY_HEADERS,
            timeout=30
        )
        data = r.json()
    except PaymentChannelConflict:
        return HttpResponse(_("Une autre tentative de paiement est déjà active."), status=409)
    except OrderAlreadyPaid:
        return redirect("payments:success")
    except PaymentAmountTooLow as exc:
        return _payment_amount_error_response(request, order_id, exc)
    except StockUnavailable as exc:
        return HttpResponse(
            _("Stock insuffisant : %(available)s disponible(s).")
            % {"available": exc.available},
            status=409,
        )
    except PaymentInitializationInProgress:
        return HttpResponse(_("Initialisation CinetPay déjà en cours."), status=409)
    except SQLiteLockRetryExhausted:
        return HttpResponse("RETRY", status=409)
    except Http404:
        raise
    except Exception:
        if payment is not None and claim_token is not None:
            try:
                _release_cinetpay_initialization(payment.id, claim_token)
            except SQLiteLockRetryExhausted:
                return HttpResponse("RETRY", status=409)
        logger.exception("Erreur CinetPay")
        return render(
            request,
            "payments/error.html",
            {"language_switch_next": reverse("payments:failure")},
        )

    payment_url = (data.get("data") or {}).get("payment_url")
    if str(data.get("code")) in ("201", "200") and payment_url:
        try:
            payment = _complete_cinetpay_initialization(
                payment.id,
                claim_token,
                payment_url,
            )
        except PaymentInitializationInProgress:
            return HttpResponse(_("Initialisation CinetPay remplacée."), status=409)
        except SQLiteLockRetryExhausted:
            return HttpResponse("RETRY", status=409)
        return redirect(payment.checkout_url)

    try:
        _release_cinetpay_initialization(payment.id, claim_token)
    except SQLiteLockRetryExhausted:
        return HttpResponse("RETRY", status=409)
    return render(
        request,
        "payments/error.html",
        {"language_switch_next": reverse("payments:failure")},
    )


@csrf_exempt
def cinetpay_ipn(request):
    """Notification serveur à serveur"""
    tx_id = request.POST.get("cpm_trans_id") or request.POST.get("transaction_id")
    if not tx_id:
        try:
            data = json.loads(request.body.decode("utf-8"))
        except (TypeError, ValueError, UnicodeDecodeError):
            return HttpResponse("INVALID_PAYLOAD", status=400)
        tx_id = data.get("transaction_id") or data.get("cpm_trans_id")
    if not tx_id:
        return HttpResponse("NO_TX", status=400)

    try:
        payment = Payment.objects.select_related("commande").get(
            transaction_id=tx_id,
            channel="CINETPAY",
        )
    except Payment.DoesNotExist:
        return HttpResponse("NO_PAYMENT", status=404)

    if payment.status in ("SUCCESS", "FAILED"):
        return HttpResponse("OK", status=200)

    if payment.status == "CANCELED":
        if OrderCancellation.objects.filter(commande=payment.commande).exists():
            provider_data = _cinetpay_check_status(tx_id)
            if (
                provider_data.get("status") == "ACCEPTED"
                and _cinetpay_payment_matches(payment, provider_data)
            ):
                try:
                    _confirm_payment(payment.id, {})
                except SQLiteLockRetryExhausted:
                    return HttpResponse("RETRY", status=409)
        return HttpResponse("OK", status=200)

    provider_data = _cinetpay_check_status(tx_id)
    status = provider_data.get("status")
    provider_currency = str(provider_data.get("currency") or "").upper()
    try:
        provider_amount = Decimal(str(provider_data.get("amount")))
    except (TypeError, ValueError):
        return HttpResponse("INVALID_AMOUNT", status=400)

    if (
        payment.commande.transaction_id != payment.transaction_id
        or provider_amount != payment.montant
        or provider_amount != payment.commande.total
        or provider_currency != payment.devise.upper()
        or provider_currency != payment.commande.currency.upper()
    ):
        return HttpResponse("PAYMENT_MISMATCH", status=400)

    if status in ("REFUSED", "CANCELED"):
        try:
            _fail_payment(payment.id, provider_data)
        except SQLiteLockRetryExhausted:
            return HttpResponse("RETRY", status=409)
        return HttpResponse("OK", status=200)
    if status != "ACCEPTED":
        return HttpResponse("OK", status=200)

    try:
        _confirm_payment(payment.id, provider_data)
    except SQLiteLockRetryExhausted:
        return HttpResponse("RETRY", status=409)
    except PaymentChannelConflict:
        return HttpResponse("INVALID_STATE", status=409)
    except StockUnavailable:
        return HttpResponse("STOCK_UNAVAILABLE", status=409)

    return HttpResponse("OK", status=200)


def _cinetpay_check_status(transaction_id):
    try:
        r = requests.post(
            f"{settings.CINETPAY_BASE_URL}/payment/check",
            json={
                "apikey": settings.CINETPAY_API_KEY,
                "site_id": settings.CINETPAY_SITE_ID,
                "transaction_id": transaction_id,
            },
            headers=CINETPAY_HEADERS,
            timeout=30
        )
        data = r.json()
        provider_data = data.get("data") or {}
        if "status" not in provider_data and data.get("status"):
            provider_data["status"] = data["status"]
        return provider_data
    except Exception:
        logger.exception("Erreur check status CinetPay")
        return {}


def _stripe_value(session, key):
    if isinstance(session, dict):
        return session.get(key)
    return getattr(session, key, None)


def _stripe_payment_matches(payment, session):
    commande = payment.commande
    return (
        _stripe_value(session, "id") == payment.transaction_id
        and commande.transaction_id == payment.transaction_id
        and _stripe_value(session, "amount_total")
        == _minor_amount(payment.montant, payment.devise)
        and str(_stripe_value(session, "currency") or "").upper()
        == payment.devise.upper()
        and payment.montant == commande.total
        and payment.devise.upper() == commande.currency.upper()
    )


def _cinetpay_payment_matches(payment, provider_data):
    try:
        provider_amount = Decimal(str(provider_data.get("amount")))
    except (TypeError, ValueError):
        return False
    provider_currency = str(provider_data.get("currency") or "").upper()
    commande = payment.commande
    return (
        commande.transaction_id == payment.transaction_id
        and provider_amount == payment.montant
        and provider_amount == commande.total
        and provider_currency == payment.devise.upper()
        and provider_currency == commande.currency.upper()
    )


def _resolve_expired_stripe_payment(payment):
    if payment.transaction_id.startswith("pending_"):
        return _cancel_payment(payment.id, {"reason": "provider_not_initialized"})

    try:
        session = stripe.checkout.Session.retrieve(payment.transaction_id)
    except Exception:
        logger.exception("Impossible de vérifier la session Stripe expirée")
        return "ACTIVE"

    if _stripe_value(session, "payment_status") == "paid":
        if not _stripe_payment_matches(payment, session):
            return "ACTIVE"
        _confirm_payment(payment.id, dict(session))
        return "SUCCESS"

    status = _stripe_value(session, "status")
    if status == "expired":
        return _cancel_payment(payment.id, dict(session))
    if status != "open":
        return "ACTIVE"

    try:
        expired_session = stripe.checkout.Session.expire(payment.transaction_id)
    except Exception:
        logger.exception("Impossible d'expirer la session Stripe")
        return "ACTIVE"
    if _stripe_value(expired_session, "status") != "expired":
        return "ACTIVE"
    return _cancel_payment(payment.id, dict(expired_session))


def _resolve_expired_cinetpay_payment(payment):
    provider_data = _cinetpay_check_status(payment.transaction_id)
    status = provider_data.get("status")
    if status == "ACCEPTED":
        if not _cinetpay_payment_matches(payment, provider_data):
            return "ACTIVE"
        _confirm_payment(payment.id, provider_data)
        return "SUCCESS"
    if status in ("REFUSED", "CANCELED"):
        _fail_payment(payment.id, provider_data)
        return "TERMINAL"
    return "ACTIVE"


def _resolve_expired_payment(payment_id):
    payment = Payment.objects.select_related("commande").get(pk=payment_id)
    if payment.status == "SUCCESS":
        return "SUCCESS"
    if payment.status in ("FAILED", "CANCELED"):
        return "TERMINAL"
    if payment.status != "PROCESSING":
        return "ACTIVE"
    if payment.channel == "STRIPE":
        return _resolve_expired_stripe_payment(payment)
    if payment.channel == "CINETPAY":
        return _resolve_expired_cinetpay_payment(payment)
    return "ACTIVE"


def cinetpay_return(request):
    tx_id = request.GET.get("transaction_id")
    provider_data = _cinetpay_check_status(tx_id) if tx_id else {}
    status = provider_data.get("status", "PENDING")
    if status == "REFUSED":
        return render(
            request,
            "payments/error.html",
            {"language_switch_next": reverse("payments:failure")},
        )
    if status == "CANCELED":
        return render(
            request,
            "payments/cancel.html",
            {"language_switch_next": reverse("payments:cancel")},
        )
    return render(
        request,
        "payments/success.html",
        {"language_switch_next": reverse("payments:success")},
    )


def cinetpay_cancel(request):
    return render(request, "payments/cancel.html")


# ================================================================
# STRIPE WEBHOOK
# ================================================================
def _stripe_session_payload(session):
    if hasattr(session, "to_dict_recursive"):
        return session.to_dict_recursive()
    return dict(session)


def _complete_donation_payment(session, metadata):
    attempt_id = metadata.get("donation_attempt_id")
    user_id = metadata.get("user_id")
    if not attempt_id or not user_id:
        return HttpResponse("INVALID_DONATION_METADATA", status=400)

    try:
        with transaction.atomic():
            attempt = DonationPaymentAttempt.objects.select_for_update().get(
                pk=attempt_id,
                utilisateur_id=user_id,
            )
            expected_amount = _minor_amount(attempt.montant, attempt.devise)
            if (
                _stripe_value(session, "id") != attempt.stripe_session_id
                or _stripe_value(session, "payment_status") != "paid"
                or _stripe_value(session, "amount_total") != expected_amount
                or str(_stripe_value(session, "currency") or "").upper() != "EUR"
                or attempt.devise != "EUR"
            ):
                return HttpResponse("DONATION_MISMATCH", status=400)

            if attempt.status == "SUCCESS" and attempt.don_id:
                return HttpResponse(status=200)
            if attempt.status != "PROCESSING" or attempt.don_id:
                return HttpResponse("INVALID_DONATION_STATE", status=409)

            from monetization.models import Don

            don = Don.objects.create(
                utilisateur=attempt.utilisateur,
                montant=attempt.montant,
            )
            attempt.don = don
            attempt.status = "SUCCESS"
            attempt.raw_response = _stripe_session_payload(session)
            attempt.save(
                update_fields=["don", "status", "raw_response", "updated_at"]
            )
    except (DonationPaymentAttempt.DoesNotExist, TypeError, ValueError):
        return HttpResponse("NO_DONATION_ATTEMPT", status=404)

    return HttpResponse(status=200)


def _close_donation_payment(session, metadata, status):
    attempt_id = metadata.get("donation_attempt_id")
    user_id = metadata.get("user_id")
    if not attempt_id or not user_id:
        return HttpResponse("INVALID_DONATION_METADATA", status=400)

    try:
        with transaction.atomic():
            attempt = DonationPaymentAttempt.objects.select_for_update().get(
                pk=attempt_id,
                utilisateur_id=user_id,
            )
            if _stripe_value(session, "id") != attempt.stripe_session_id:
                return HttpResponse("DONATION_MISMATCH", status=400)
            if attempt.status == "SUCCESS":
                return HttpResponse(status=200)
            if attempt.status in ("FAILED", "CANCELED"):
                return HttpResponse(status=200)
            if attempt.status != "PROCESSING" or attempt.don_id:
                return HttpResponse("INVALID_DONATION_STATE", status=409)

            attempt.status = status
            attempt.raw_response = _stripe_session_payload(session)
            attempt.save(update_fields=["status", "raw_response", "updated_at"])
    except (DonationPaymentAttempt.DoesNotExist, TypeError, ValueError):
        return HttpResponse("NO_DONATION_ATTEMPT", status=404)

    return HttpResponse(status=200)


@csrf_exempt
def stripe_webhook(request):
    payload = request.body
    sig_header = request.META.get("HTTP_STRIPE_SIGNATURE")
    endpoint_secret = settings.STRIPE_WEBHOOK_SECRET

    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, endpoint_secret
        )
    except ValueError:
        return HttpResponse(status=400)
    except stripe.error.SignatureVerificationError:
        return HttpResponse(status=400)

    if event["type"] in REFUND_EVENT_TYPES:
        try:
            process_refund_event(event)
        except RefundMismatch:
            return HttpResponse("REFUND_MISMATCH", status=400)
        except RefundWebhookRetry:
            return HttpResponse("RETRY", status=409)
        except IntegrityError:
            return HttpResponse("RETRY", status=409)
        return HttpResponse(status=200)

    donation_event_statuses = {
        "checkout.session.async_payment_failed": "FAILED",
        "checkout.session.expired": "CANCELED",
    }
    if event["type"] == "checkout.session.completed" or event["type"] in donation_event_statuses:
        donation_session = event["data"]["object"]
        donation_metadata = donation_session.get("metadata") or {}
        if donation_metadata.get("payment_kind") == "donation":
            if event["type"] == "checkout.session.completed":
                return _complete_donation_payment(
                    donation_session,
                    donation_metadata,
                )
            return _close_donation_payment(
                donation_session,
                donation_metadata,
                donation_event_statuses[event["type"]],
            )

    subscription_metadata = event["data"]["object"].get("metadata") or {}
    is_subscription_checkout = (
        event["type"] == "checkout.session.completed"
        and subscription_metadata.get("payment_kind") == "subscription"
    )
    if is_subscription_checkout or event["type"] in {
        "invoice.paid",
        "invoice.payment_failed",
        "customer.subscription.updated",
        "customer.subscription.deleted",
    }:
        try:
            process_subscription_event(event)
        except SubscriptionWebhookMismatch:
            return HttpResponse("SUBSCRIPTION_MISMATCH", status=400)
        except SubscriptionWebhookRetry:
            return HttpResponse("RETRY", status=409)
        except IntegrityError:
            return HttpResponse("RETRY", status=409)
        return HttpResponse(status=200)

    # ✅ Paiement réussi
    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        metadata = session.get("metadata") or {}
        commande_id = metadata.get("commande_id")
        user_id = metadata.get("user_id")
        payment_id = metadata.get("payment_id")

        if not all((commande_id, user_id, payment_id)):
            return HttpResponse(status=200)

        try:
            payment = Payment.objects.select_related("commande").get(
                id=payment_id,
                commande_id=commande_id,
                commande__client_id=user_id,
                channel="STRIPE",
            )
            if payment.status in ("SUCCESS", "FAILED"):
                return HttpResponse(status=200)
            if (
                payment.status == "CANCELED"
                and not OrderCancellation.objects.filter(
                    commande=payment.commande
                ).exists()
            ):
                return HttpResponse(status=200)
            expected_amount = _minor_amount(payment.montant, payment.devise)
            if (
                session.get("id") != payment.transaction_id
                or payment.commande.transaction_id != payment.transaction_id
                or session.get("payment_status") != "paid"
                or session.get("amount_total") != expected_amount
                or str(session.get("currency") or "").upper() != payment.devise.upper()
                or payment.montant != payment.commande.total
                or payment.devise.upper() != payment.commande.currency.upper()
            ):
                return HttpResponse("PAYMENT_MISMATCH", status=400)

            _confirm_payment(
                payment.id,
                {} if payment.status == "CANCELED" else dict(session),
            )

        except Payment.DoesNotExist:
            return HttpResponse("NO_PAYMENT", status=404)
        except PaymentChannelConflict:
            return HttpResponse("INVALID_STATE", status=409)
        except StockUnavailable:
            return HttpResponse("STOCK_UNAVAILABLE", status=409)
        except SQLiteLockRetryExhausted:
            return HttpResponse("RETRY", status=409)

    # ❌ Paiement échoué ou annulé
    elif event["type"] in (
        "checkout.session.async_payment_failed",
        "checkout.session.expired",
    ):
        session = event["data"]["object"]
        metadata = session.get("metadata") or {}
        commande_id = metadata.get("commande_id")
        payment_id = metadata.get("payment_id")

        if not all((commande_id, payment_id)):
            return HttpResponse(status=200)

        try:
            payment = Payment.objects.get(
                id=payment_id,
                commande_id=commande_id,
                channel="STRIPE",
                transaction_id=session.get("id"),
            )
            _fail_payment(payment.id, dict(session))
        except Payment.DoesNotExist:
            return HttpResponse("NO_PAYMENT", status=404)
        except SQLiteLockRetryExhausted:
            return HttpResponse("RETRY", status=409)

    return HttpResponse(status=200)



# ================================================================
# SUCCESS / CANCEL
# ================================================================
def paiement_reussi(request):
    return render(request, "payments/success.html")


def paiement_annule(request):
    commande = _stripe_cancel_order_for_request(request)
    cancellation = (
        getattr(commande, "cancellation", None) if commande is not None else None
    )
    commande_payable = bool(
        commande is not None
        and cancellation is None
        and commande.payment_status
        in {"PENDING", "PROCESSING", "FAILED", "CANCELED"}
    )
    commande_deja_payee = bool(
        commande is not None
        and cancellation is None
        and commande.payment_status == "SUCCESS"
    )
    commande_remboursee = bool(
        commande is not None
        and cancellation is None
        and commande.payment_status == "REFUNDED"
    )
    return render(
        request,
        "payments/cancel.html",
        {
            "commande": commande,
            "commande_annulee": cancellation is not None,
            "commande_payable": commande_payable,
            "commande_deja_payee": commande_deja_payee,
            "commande_remboursee": commande_remboursee,
        },
    )
