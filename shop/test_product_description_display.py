from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .models import Categorie, Produit


class ProductDescriptionDisplayTests(TestCase):
    def test_long_description_fully_present_on_detail_page(self):
        category = Categorie.objects.create(nom="Guides digitaux", slug="guides")
        long_description = (
            "Première phrase de la description. "
            + "Contenu détaillé du guide, prompts et check-lists. " * 12
            + "Phrase finale qui doit rester visible."
        )
        product = Produit.objects.create(
            nom="Guide complet",
            slug="guide-complet",
            description=long_description,
            prix=Decimal("12.00"),
            categorie=category,
        )
        response = self.client.get(
            reverse("shop:detail", kwargs={"slug": product.slug})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Première phrase de la description.")
        self.assertContains(response, "Phrase finale qui doit rester visible.")


class ProductDescriptionCssTests(SimpleTestCase):
    def test_detail_description_not_clamped_but_card_stays_truncated(self):
        css = (
            Path(settings.BASE_DIR) / "static" / "css" / "shop.css"
        ).read_text(encoding="utf-8")
        detail_block = css.split(".product-description {", 1)[1].split("}", 1)[0]
        self.assertIn("max-height: none", detail_block)
        self.assertIn("overflow: visible", detail_block)
        self.assertNotIn("line-clamp: 3", detail_block)
        # Shop cards keep their intended truncation.
        self.assertIn(".shop-card-description", css)
        self.assertIn("-webkit-line-clamp: 3", css)
