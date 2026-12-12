from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .models import Article
from .templatetags.article_content import render_article_content


class RenderArticleContentFilterTests(SimpleTestCase):
    def test_heading_rendered_without_hashes(self):
        html = render_article_content("Intro.\n\n## Voyager malin\n\nTexte.")
        self.assertIn("<h2>Voyager malin</h2>", html)
        self.assertNotIn("##", html)

    def test_sub_heading_rendered_as_h3(self):
        html = render_article_content("### Détails\n\nTexte.")
        self.assertIn("<h3>Détails</h3>", html)
        self.assertNotIn("###", html)

    def test_markdown_internal_link_clickable(self):
        html = render_article_content(
            "**[Découvrir le pack — 19 €](/shop/produit/pack-guides-teyilawson/)**"
        )
        self.assertIn(
            '<a href="/shop/produit/pack-guides-teyilawson/">'
            "Découvrir le pack — 19 €</a>",
            html,
        )
        self.assertIn("<strong>", html)

    def test_bare_internal_and_external_urls_clickable(self):
        html = render_article_content(
            "Voir /shop/produit/voyager-malin-avec-ia/ et "
            "https://example.com/guide."
        )
        self.assertIn(
            '<a href="/shop/produit/voyager-malin-avec-ia/">'
            "/shop/produit/voyager-malin-avec-ia/</a>",
            html,
        )
        self.assertIn(
            '<a href="https://example.com/guide" '
            'rel="noopener noreferrer">https://example.com/guide</a>.',
            html,
        )

    def test_injected_html_is_escaped(self):
        html = render_article_content(
            '<script>alert("xss")</script>\n\n'
            "[clique](javascript:alert(1))"
        )
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn('href="javascript:', html)

    def test_paragraphs_preserved(self):
        html = render_article_content("Premier paragraphe.\n\nSecond paragraphe.")
        self.assertIn("<p>Premier paragraphe.</p>", html)
        self.assertIn("<p>Second paragraphe.</p>", html)


class ArticleDetailRenderingTests(TestCase):
    def test_detail_page_renders_headings_and_links(self):
        article = Article.objects.create(
            titre="Pack guides",
            slug="pack-guides-test",
            contenu=(
                "Présentation.\n\n"
                "## Les guides\n\n"
                "[Voir le pack](/shop/produit/pack-guides-teyilawson/)"
            ),
        )
        response = self.client.get(
            reverse("articles:article_detail", kwargs={"slug": article.slug})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h2>Les guides</h2>")
        self.assertContains(
            response, '<a href="/shop/produit/pack-guides-teyilawson/">'
        )
        self.assertNotContains(response, "## Les guides")
