from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from inventory.models import Item, Location, Stocktake
from inventory.stocktake import record_item_scan

User = get_user_model()


class MissingItemTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="writer", password="x", is_supervisor=True)
        self.room = Location.objects.create(name="Lab")
        self.client = Client()
        self.client.login(username="writer", password="x")

    def make(self, name):
        return Item.objects.create(
            name=name, location=self.room, created_by=self.user, updated_by=self.user
        )

    def test_mark_missing_and_found(self):
        item = self.make("Eyepiece")
        detail = self.client.get(reverse("inventory:item_detail", args=[item.pk]))
        self.assertContains(detail, "Mark as missing")
        self.client.post(reverse("inventory:item_mark_missing", args=[item.pk]))
        item.refresh_from_db()
        self.assertTrue(item.is_missing)
        detail = self.client.get(reverse("inventory:item_detail", args=[item.pk]))
        self.assertContains(detail, "chip-missing")
        self.assertContains(detail, "Found it")
        self.assertContains(detail, "Missing since")
        self.assertNotContains(detail, "Mark as missing")

        self.client.post(reverse("inventory:item_mark_found", args=[item.pk]))
        item.refresh_from_db()
        self.assertFalse(item.is_missing)
        self.assertIsNotNone(item.last_seen_at)

    def test_mark_missing_requires_post(self):
        item = self.make("Eyepiece")
        resp = self.client.get(reverse("inventory:item_mark_missing", args=[item.pk]))
        self.assertEqual(resp.status_code, 405)
        item.refresh_from_db()
        self.assertFalse(item.is_missing)

    def test_read_only_user_cannot_mark_missing(self):
        item = self.make("Eyepiece")
        User.objects.create_user(username="reader", password="x")
        reader = Client()
        reader.login(username="reader", password="x")
        reader.post(reverse("inventory:item_mark_missing", args=[item.pk]))
        item.refresh_from_db()
        self.assertFalse(item.is_missing)

    def test_search_filter_chip_and_export(self):
        lost = self.make("Lost filter")
        self.make("Present filter")
        self.client.post(reverse("inventory:item_mark_missing", args=[lost.pk]))
        found = self.client.get(reverse("inventory:search"), {"missing": "1"})
        self.assertContains(found, "Lost filter")
        self.assertNotContains(found, "Present filter")
        self.assertContains(found, "chip-missing")
        self.assertContains(found, "Missing ×")
        export = self.client.get(reverse("inventory:export_csv"), {"missing": "1"}).content.decode()
        header, *rows = export.strip().splitlines()
        self.assertIn("missing_since", header.split(","))
        self.assertEqual(len(rows), 1)
        self.assertIn("Lost filter", rows[0])

    def test_still_here_and_stocktake_scan_clear_missing(self):
        item = self.make("Eyepiece")
        self.client.post(reverse("inventory:item_mark_missing", args=[item.pk]))
        self.client.post(reverse("inventory:still_here", args=[item.pk]))
        item.refresh_from_db()
        self.assertFalse(item.is_missing)

        self.client.post(reverse("inventory:item_mark_missing", args=[item.pk]))
        stocktake = Stocktake.objects.create(started_by=self.user)
        record_item_scan(stocktake, item, self.user)
        item.refresh_from_db()
        self.assertFalse(item.is_missing)


class SearchLocationDropdownTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="writer", password="x", is_supervisor=True)
        self.client = Client()
        self.client.login(username="writer", password="x")

    def test_rooms_are_sorted_groups_with_sorted_places(self):
        zeta = Location.objects.create(name="Zeta room")
        alpha = Location.objects.create(name="alpha room")
        Location.objects.create(name="shelf", parent=zeta)
        Location.objects.create(name="Bench", parent=zeta)
        Location.objects.create(name="Cupboard", parent=alpha)
        resp = self.client.get(reverse("inventory:search"))
        groups = [
            (room.name, [p.name for p in places]) for room, places in resp.context["location_groups"]
        ]
        self.assertEqual(
            groups, [("alpha room", ["Cupboard"]), ("Zeta room", ["Bench", "shelf"])]
        )
        html = resp.content.decode()
        self.assertIn('<optgroup label="alpha room">', html)
        self.assertIn("All in Zeta room", html)

    def test_filters_order_container_before_project(self):
        html = self.client.get(reverse("inventory:search")).content.decode()
        self.assertLess(html.index('name="container"'), html.index('name="project"'))


class StocktakeMarkMissingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="writer", password="x", is_supervisor=True)
        self.room = Location.objects.create(name="Lab")
        self.client = Client()
        self.client.login(username="writer", password="x")

    def make(self, name):
        return Item.objects.create(
            name=name, location=self.room, created_by=self.user, updated_by=self.user
        )

    def test_mark_selected_not_found_items_after_finishing(self):
        seen = self.make("Seen scope")
        lost = self.make("Lost scope")
        kept = self.make("Unticked scope")
        stocktake = Stocktake.objects.create(started_by=self.user, scope_location=self.room)
        record_item_scan(stocktake, seen, self.user)
        url = reverse("inventory:stocktake_mark_missing", args=[stocktake.pk])

        detail = self.client.get(reverse("inventory:stocktake_detail", args=[stocktake.pk]))
        self.assertNotContains(detail, "Mark selected as missing")
        resp = self.client.post(url, {"items": [lost.pk]})
        self.assertEqual(resp.status_code, 404)

        self.client.post(reverse("inventory:stocktake_finish", args=[stocktake.pk]))
        detail = self.client.get(reverse("inventory:stocktake_detail", args=[stocktake.pk]))
        self.assertContains(detail, "Mark selected as missing")
        # A scanned item in the POST is ignored, only not-found items are marked.
        self.client.post(url, {"items": [lost.pk, seen.pk]})
        for item in (seen, lost, kept):
            item.refresh_from_db()
        self.assertTrue(lost.is_missing)
        self.assertFalse(seen.is_missing)
        self.assertFalse(kept.is_missing)
        detail = self.client.get(reverse("inventory:stocktake_detail", args=[stocktake.pk]))
        self.assertContains(detail, "chip-missing")

    def test_other_users_stocktake_is_not_accessible(self):
        lost = self.make("Lost scope")
        other = User.objects.create_user(username="other", password="x", is_supervisor=True)
        stocktake = Stocktake.objects.create(
            started_by=other, finished_at=timezone.now()
        )
        resp = self.client.post(
            reverse("inventory:stocktake_mark_missing", args=[stocktake.pk]),
            {"items": [lost.pk]},
        )
        self.assertEqual(resp.status_code, 404)
        lost.refresh_from_db()
        self.assertFalse(lost.is_missing)


class LocationGroupingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="writer", password="x", is_supervisor=True)
        self.client = Client()
        self.client.login(username="writer", password="x")
        self.zeta = Location.objects.create(name="Zeta room")
        self.alpha = Location.objects.create(name="alpha room")
        Location.objects.create(name="shelf", parent=self.zeta)
        Location.objects.create(name="Bench", parent=self.zeta)

    def test_labels_page_groups_locations_by_room(self):
        resp = self.client.get(reverse("inventory:labels"))
        html = resp.content.decode()
        self.assertIn('<p class="label-group-title">alpha room</p>', html)
        self.assertLess(html.index("alpha room"), html.index("Zeta room"))
        self.assertLess(html.index("> Bench"), html.index("> shelf"))

    def test_room_selects_sort_case_insensitively(self):
        from inventory.forms import PlaceForm

        rooms = [r.name for r in PlaceForm().fields["room"].queryset]
        self.assertEqual(rooms, ["alpha room", "Zeta room"])
