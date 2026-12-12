"""Regression tests for paid digital delivery (guides PDF).

Production incident of 2026-12-12: the public product page exposed
the direct Cloudinary URL of the paid PDF, while the post-purchase
download answered "temporairement indisponible" because the file was
opened through the image media storage instead of a raw storage.
"""

import uuid
from decimal import Decimal
from io import BytesIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import translation

from shop.models import Cart, CartItem, Commande, LigneCommande, Produit
from shop.services import finalize_paid_order
from shop.storage import PrivateRawCloudinaryStorage


class DigitalDeliveryTests(TestCase):
    def setUp(self):
        translation.activate("fr")
        self.addCleanup(translation.deactivate)
        user_model = get_user_model()
        self.customer = user_model.objects.create_user(
            email="digital-buyer@example.com",
            password="test-password",
        )
        self.other = user_model.objects.create_user(
            email="digital-other@example.com",
            password="test-password",
        )
        self.guide = Produit.objects.create(
            nom="Voyager malin avec l'IA",
            slug="voyager-malin-test",
            prix=Decimal("12.00"),
            fichier="produits/fichiers/guide-secret.pdf",
        )
        self.physical = Produit.objects.create(
            nom="Jean physique",
            slug="jean-physique-test",
            prix=Decimal("29.90"),
            stock=5,
        )

    def _paid_order(self, client=None, payment_status="SUCCESS"):
        order = Commande.objects.create(
            client=client or self.customer,
            total=Decimal("12.00"),
            currency="EUR",
            payment_status=payment_status,
        )
        line = LigneCommande.objects.create(
            commande=order,
            produit=self.guide,
            quantite=1,
            prix_unitaire=Decimal("12.00"),
        )
        return order, line

    # (a) Public product page must never expose the paid file.
    def test_public_product_page_has_no_file_link(self):
        response = self.client.get(
            reverse("shop:detail", args=[self.guide.slug])
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "guide-secret.pdf")
        self.assertNotContains(response, "produits/fichiers")
        self.assertNotContains(response, "cloudinary")
        self.assertNotContains(response, "Ressource associée")
        self.assertContains(
            response, "Disponible après confirmation du paiement."
        )

    # (b) Download refused without a paid order of one's own.
    def test_download_refused_for_anonymous_unpaid_and_other_customer(self):
        order, line = self._paid_order()
        url = reverse(
            "shop:telecharger_fichier_commande", args=[order.pk, line.pk]
        )
        # Anonymous: redirected to login.
        self.assertEqual(self.client.get(url).status_code, 302)
        # Another customer: 404, storage never opened.
        self.client.force_login(self.other)
        with patch.object(self.guide.fichier.storage, "open") as storage_open:
            self.assertEqual(self.client.get(url).status_code, 404)
        storage_open.assert_not_called()
        # Owner but payment not confirmed: 404.
        order.payment_status = "PENDING"
        order.save(update_fields=["payment_status"])
        self.client.force_login(self.customer)
        with patch.object(self.guide.fichier.storage, "open") as storage_open:
            self.assertEqual(self.client.get(url).status_code, 404)
        storage_open.assert_not_called()

    # (c) Paid buyer downloads through the authenticated view.
    def test_paid_buyer_can_download(self):
        order, line = self._paid_order()
        self.client.force_login(self.customer)
        url = reverse(
            "shop:telecharger_fichier_commande", args=[order.pk, line.pk]
        )
        with patch.object(
            self.guide.fichier.storage,
            "open",
            return_value=BytesIO(b"%PDF-guide"),
        ) as storage_open:
            response = self.client.get(url)
            body = b"".join(response.streaming_content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body, b"%PDF-guide")
        self.assertIn("attachment", response["Content-Disposition"])
        storage_open.assert_called_once_with(
            "produits/fichiers/guide-secret.pdf", "rb"
        )

    def test_missing_file_returns_404(self):
        order, line = self._paid_order()
        self.client.force_login(self.customer)
        url = reverse(
            "shop:telecharger_fichier_commande", args=[order.pk, line.pk]
        )
        with patch.object(
            self.guide.fichier.storage,
            "open",
            side_effect=FileNotFoundError,
        ):
            self.assertEqual(self.client.get(url).status_code, 404)

    # (d) Digital-only checkout needs no shipping address.
    def test_digital_checkout_without_address(self):
        cart = Cart.objects.create(user=self.customer, actif=True)
        CartItem.objects.create(cart=cart, produit=self.guide, quantite=1)
        self.client.force_login(self.customer)

        response = self.client.get(reverse("shop:checkout"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Aucune adresse de livraison nécessaire")
        self.assertNotContains(response, 'name="rue"')

        response = self.client.post(
            reverse("shop:checkout"),
            {"checkout_token": str(uuid.uuid4())},
        )
        self.assertEqual(response.status_code, 302)
        order = Commande.objects.get(client=self.customer)
        self.assertIsNone(order.adresse)
        self.assertTrue(order.is_digital_only)

        # Payment choice page is reachable without an address.
        response = self.client.get(
            reverse("payments:choice", args=[order.pk])
        )
        self.assertEqual(response.status_code, 200)

    def test_physical_checkout_still_requires_address(self):
        cart = Cart.objects.create(user=self.customer, actif=True)
        CartItem.objects.create(cart=cart, produit=self.physical, quantite=1)
        self.client.force_login(self.customer)

        response = self.client.get(reverse("shop:checkout"))
        self.assertContains(response, 'name="rue"')

        response = self.client.post(
            reverse("shop:checkout"),
            {"checkout_token": str(uuid.uuid4())},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Commande.objects.filter(client=self.customer).exists())

    def test_paid_digital_order_is_delivered_without_shipping(self):
        order, _line = self._paid_order(payment_status="PENDING")
        order.payment_status = "SUCCESS"
        order.save(update_fields=["payment_status"])
        finalize_paid_order(order.pk)
        order.refresh_from_db()
        self.assertEqual(order.fulfillment_status, "DELIVERED")
        self.assertIsNotNone(order.delivered_at)
        self.assertEqual(order.carrier, "")
        self.assertEqual(order.tracking_number, "")

    def test_paid_physical_order_still_to_prepare(self):
        order = Commande.objects.create(
            client=self.customer,
            total=Decimal("29.90"),
            currency="EUR",
            payment_status="SUCCESS",
        )
        LigneCommande.objects.create(
            commande=order,
            produit=self.physical,
            quantite=1,
            prix_unitaire=Decimal("29.90"),
        )
        finalize_paid_order(order.pk)
        order.refresh_from_db()
        self.assertEqual(order.fulfillment_status, "TO_PREPARE")
        self.assertIsNone(order.delivered_at)


class PrivateRawStorageTests(SimpleTestCase):
    """The storage must address raw, authenticated Cloudinary assets."""

    def test_signed_url_uses_raw_authenticated_delivery(self):
        storage = PrivateRawCloudinaryStorage()
        with patch(
            "shop.storage.cloudinary.utils.cloudinary_url",
            return_value=("https://example.test/signed", {}),
        ) as cloudinary_url:
            url = storage.url("produits/fichiers/guide.pdf")
        self.assertEqual(url, "https://example.test/signed")
        _args, kwargs = cloudinary_url.call_args
        self.assertEqual(kwargs["resource_type"], "raw")
        self.assertEqual(kwargs["type"], "authenticated")
        self.assertTrue(kwargs["sign_url"])

    def test_open_404_raises_file_not_found(self):
        storage = PrivateRawCloudinaryStorage()
        response = MagicMock(status_code=404)
        with patch.object(
            storage, "_signed_url", return_value="https://example.test/x"
        ), patch("shop.storage.requests.get", return_value=response):
            with self.assertRaises(FileNotFoundError):
                storage.open("produits/fichiers/guide.pdf", "rb")

    def test_save_uploads_raw_authenticated(self):
        storage = PrivateRawCloudinaryStorage()
        with patch(
            "shop.storage.cloudinary.uploader.upload",
            return_value={"public_id": "media/produits/fichiers/guide.pdf"},
        ) as upload:
            name = storage.save(
                "produits/fichiers/guide.pdf", BytesIO(b"%PDF")
            )
        self.assertEqual(name, "media/produits/fichiers/guide.pdf")
        _args, kwargs = upload.call_args
        self.assertEqual(kwargs["resource_type"], "raw")
        self.assertEqual(kwargs["type"], "authenticated")
