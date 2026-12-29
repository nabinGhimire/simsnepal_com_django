from datetime import date

from django.contrib.sitemaps import Sitemap
from django.urls import reverse


class FrontendSitemap(Sitemap):
    PRIORITIES = {
        'home': 1.0,
        'features': 0.9,
        'pricing': 0.8,
        'about': 0.6,
        'faq': 0.6,
        'contact': 0.5,
    }

    FREQUENCIES = {
        'home': 'weekly',
        'features': 'weekly',
    }

    def items(self):
        return ['home', 'features', 'pricing', 'faq', 'about', 'contact']

    def location(self, item):
        return reverse(item)

    def lastmod(self, item):
        return date(2026, 12, 29)

    def changefreq(self, item):
        return self.FREQUENCIES.get(item, 'monthly')

    def priority(self, item):
        return self.PRIORITIES.get(item, 0.5)
