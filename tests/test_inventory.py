import re
from io import BytesIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from PIL import Image

from accounts.permissions import user_can_admin, user_can_read, user_can_write
from inventory.code128 import code128_bits
from inventory.labels import (
    CABLE_FLAG_MM,
    CABLE_TAB_MM,
    CODE_BARCODE,
    CODE_QR,
    DPI,
    LABEL_SIZES,
    MARGIN_COMPACT_MM,
    MARGIN_LARGE_MM,
    MARGIN_MEDIUM_MM,
    mm_to_px,
    render_label_png,
    sil_rem,
)
from inventory.models import Category, Item, Loan, Location, Project, StocktakeScan

User = get_user_model()


class PermissionsTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(
            username="student", password="x", is_student=True
        )
        self.supervisor = User.objects.create_user(
            username="supervisor", password="x", is_supervisor=True
        )
        self.staff = User.objects.create_user(
            username="staff", password="x", is_staff=True
        )
        self.outsider = User.objects.create_user(username="outsider", password="x")

    def test_role_matrix(self):
        self.assertTrue(user_can_read(self.student))
        self.assertFalse(user_can_write(self.student))
        self.assertFalse(user_can_admin(self.student))

        self.assertTrue(user_can_read(self.supervisor))
        self.assertTrue(user_can_write(self.supervisor))
        self.assertFalse(user_can_admin(self.supervisor))

        self.assertTrue(user_can_read(self.staff))
        self.assertTrue(user_can_write(self.staff))
        self.assertTrue(user_can_admin(self.staff))

        self.assertFalse(user_can_read(self.outsider))
        self.assertFalse(user_can_write(self.outsider))


class InventoryFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.reader = User.objects.create_user(
            username="reader", password="x", is_student=True
        )
        self.loc = Location.objects.create(name="Observatory")
        self.box = Location.objects.create(name="Box A", parent=self.loc)
        self.client = Client()

    def test_create_item_and_loan(self):
        self.client.login(username="writer", password="x")
        Category.objects.create(name="Optics")
        resp = self.client.get(reverse("inventory:item_create"))
        self.assertContains(resp, "Required")
        self.assertContains(resp, "Quantity *")
        self.assertContains(resp, "Categories *")
        self.assertContains(resp, "Room *")
        self.assertContains(resp, "Tools → Locations")
        self.assertContains(resp, 'name="room"')
        self.assertContains(resp, 'name="category_1"')
        self.assertContains(resp, 'name="category_pick"')
        self.assertContains(resp, 'value="Optics"')
        self.assertContains(resp, "Optics")
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "Filter wheel",
                "room": self.loc.pk,
                "place": self.box.pk,
                "quantity": 1,
                "category_1": "Filter",
                "description": "",
                "comment": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        item = Item.objects.get(name="Filter wheel")
        self.assertEqual(item.inventory_number, f"#{item.pk:04d}")
        self.assertEqual(item.categories.get().name, "Filter")
        self.assertEqual(item.location.path_display(), "Observatory / Box A")

        resp = self.client.post(
            reverse("inventory:loan_create", args=[item.pk]),
            {
                "borrower_name": "Guest",
                "borrower_contact": "guest@example.com",
                "due_date": "2099-01-01",
                "note": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(item.loans.filter(returned_at__isnull=True).exists())

        # second open loan must fail at DB/constraint level via view guard
        resp = self.client.post(
            reverse("inventory:loan_create", args=[item.pk]),
            {
                "borrower_name": "Other",
                "borrower_contact": "",
                "due_date": "2099-02-01",
                "note": "",
            },
        )
        self.assertEqual(Loan.objects.filter(item=item, returned_at__isnull=True).count(), 1)

    def test_reader_cannot_create(self):
        self.client.login(username="reader", password="x")
        resp = self.client.get(reverse("inventory:item_create"))
        self.assertEqual(resp.status_code, 403)

    def test_take_photo_from_detail(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings

        item = Item.objects.create(
            name="Camera body",
            location=self.loc,
            created_by=self.user,
            updated_by=self.user,
        )
        self.client.login(username="reader", password="x")
        detail = self.client.get(reverse("inventory:item_detail", args=[item.pk]))
        self.assertNotContains(detail, "Take photo")
        buf = BytesIO()
        Image.new("RGB", (12, 12), "red").save(buf, format="JPEG")
        photo = SimpleUploadedFile("cam.jpg", buf.getvalue(), content_type="image/jpeg")
        denied = self.client.post(
            reverse("inventory:item_photo", args=[item.pk]),
            {"photo": photo},
        )
        self.assertEqual(denied.status_code, 403)

        self.client.login(username="writer", password="x")
        detail = self.client.get(reverse("inventory:item_detail", args=[item.pk]))
        self.assertContains(detail, "Take photo")
        self.assertContains(detail, 'capture="environment"')
        buf = BytesIO()
        Image.new("RGB", (12, 12), "blue").save(buf, format="JPEG")
        photo = SimpleUploadedFile("cam.jpg", buf.getvalue(), content_type="image/jpeg")
        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                resp = self.client.post(
                    reverse("inventory:item_photo", args=[item.pk]),
                    {"photo": photo},
                )
                self.assertEqual(resp.status_code, 302)
                item.refresh_from_db()
                self.assertTrue(item.photo)
                self.assertTrue(item.photo.url.startswith("/media/"))
                replaced = self.client.get(reverse("inventory:item_detail", args=[item.pk]))
                self.assertContains(replaced, "Replace photo")
                self.assertContains(replaced, 'src="/media/')

    def test_search_requires_role(self):
        outsider = User.objects.create_user(username="x", password="x")
        self.client.login(username="x", password="x")
        resp = self.client.get(reverse("inventory:search"))
        self.assertEqual(resp.status_code, 403)

    def test_search_does_not_repeat_items(self):
        from inventory.search import filter_items

        optics = Category.objects.create(name="Optics")
        camera = Category.objects.create(name="Camera optics")
        item = Item.objects.create(
            name="Adapter ring",
            location=self.loc,
            created_by=self.user,
            updated_by=self.user,
        )
        item.categories.add(optics, camera)
        self.client.login(username="writer", password="x")
        pks = list(filter_items(Item.objects.all(), q="optics").values_list("pk", flat=True))
        self.assertEqual(pks.count(item.pk), 1)
        html = self.client.get(reverse("inventory:search"), {"q": "optics"})
        self.assertEqual(html.content.decode().count(item.name), 1)

    def test_search_by_inventory_number(self):
        from inventory.search import filter_items

        item = Item.objects.create(
            name="Quiet name xyz",
            location=self.loc,
            created_by=self.user,
            updated_by=self.user,
        )
        self.client.login(username="writer", password="x")
        for q in (item.inventory_number, f"#{item.pk}", str(item.pk)):
            pks = list(filter_items(Item.objects.all(), q=q).values_list("pk", flat=True))
            self.assertIn(item.pk, pks, msg=q)
            resp = self.client.get(reverse("inventory:search"), {"q": q})
            self.assertContains(resp, "Quiet name xyz")

    def test_short_urls(self):
        item = Item.objects.create(
            name="Camera",
            location=self.loc,
            created_by=self.user,
            updated_by=self.user,
        )
        self.client.login(username="reader", password="x")
        resp = self.client.get(reverse("item_short", args=[item.pk]))
        self.assertEqual(resp.status_code, 200)
        resp = self.client.get(reverse("location_short", args=[self.loc.pk]))
        self.assertEqual(resp.status_code, 200)

    def test_category_reuse_case_insensitive(self):
        t1, created1 = Category.get_or_create_by_name("CCD")
        t2, created2 = Category.get_or_create_by_name("ccd")
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(t1.pk, t2.pk)

    def test_up_to_four_categories_and_reuse(self):
        Category.objects.create(name="CCD")
        self.client.login(username="writer", password="x")
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "Camera",
                "room": self.loc.pk,
                "quantity": 1,
                "description": "",
                "comment": "",
                "category_1": "ccd",
                "category_2": "Optics",
                "category_3": "Imaging",
                "category_4": "Sensor",
                "category_5": "Extra",
            },
        )
        self.assertEqual(resp.status_code, 302)
        item = Item.objects.get(name="Camera")
        names = list(item.categories.order_by("name").values_list("name", flat=True))
        self.assertEqual(names, ["CCD", "Imaging", "Optics", "Sensor"])
        self.assertEqual(Category.objects.filter(name__iexact="ccd").count(), 1)
        self.assertFalse(Category.objects.filter(name="Extra").exists())
        resp = self.client.get(reverse("inventory:item_edit", args=[item.pk]))
        self.assertContains(resp, 'name="category_pick"')
        self.assertContains(resp, 'value="CCD"')
        self.assertContains(resp, 'value="Optics"')
        self.assertContains(resp, "checked", html=False)
        self.assertNotContains(resp, 'name="category_5"')

    def test_pick_existing_category_without_typing(self):
        Category.objects.create(name="Optics")
        Category.objects.create(name="Camera")
        self.client.login(username="writer", password="x")
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "Lens",
                "room": self.loc.pk,
                "quantity": 1,
                "description": "",
                "comment": "",
                "category_pick": ["Optics", "Camera"],
            },
        )
        self.assertEqual(resp.status_code, 302)
        item = Item.objects.get(name="Lens")
        names = list(item.categories.order_by("name").values_list("name", flat=True))
        self.assertEqual(names, ["Camera", "Optics"])
        resp = self.client.get(reverse("inventory:item_edit", args=[item.pk]))
        html = resp.content.decode()
        self.assertIn('name="category_pick"', html)
        self.assertRegex(html, r'value="Optics"\s+checked')
        self.assertRegex(html, r'value="Camera"\s+checked')

    def test_more_than_four_categories_is_rejected(self):
        for name in ("Optics", "Camera", "Filter", "Cable", "Mount"):
            Category.objects.create(name=name)
        self.client.login(username="writer", password="x")
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "Too many cats",
                "room": self.loc.pk,
                "quantity": 1,
                "description": "",
                "comment": "",
                "category_pick": ["Optics", "Camera", "Filter", "Cable", "Mount"],
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "At most 4 categories are allowed.")
        self.assertFalse(Item.objects.filter(name="Too many cats").exists())

    def test_category_required(self):
        self.client.login(username="writer", password="x")
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "No category",
                "room": self.loc.pk,
                "quantity": 1,
                "description": "",
                "comment": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Item.objects.filter(name="No category").exists())

    def test_project_container_and_approximate_quantity(self):
        self.client.login(username="writer", password="x")
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "M4 screws",
                "room": self.loc.pk,
                "quantity": 80,
                "quantity_is_approximate": "on",
                "new_container_name": "Crate 4",
                "project_name": "Sternwarte 2026",
                "category_1": "Hardware",
                "description": "",
                "comment": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        item = Item.objects.get(name="M4 screws")
        self.assertEqual(item.quantity_display, "~80")
        self.assertTrue(item.quantity_is_approximate)
        crate = item.stored_in
        self.assertEqual(crate.name, "Crate 4")
        self.assertTrue(crate.is_container)
        self.assertEqual(crate.location_id, self.loc.pk)
        self.assertEqual([c.name for c in crate.categories.all()], ["Container"])
        self.assertEqual(item.project.name, "Sternwarte 2026")

        reused, created = Project.get_or_create_by_name("sternwarte 2026")
        self.assertFalse(created)
        self.assertEqual(reused.pk, item.project_id)

        self.client.login(username="reader", password="x")
        search = self.client.get(reverse("inventory:search"), {"project": item.project_id})
        self.assertContains(search, "M4 screws")
        search = self.client.get(reverse("inventory:search"), {"container": crate.pk})
        self.assertContains(search, "M4 screws")
        detail = self.client.get(reverse("inventory:item_detail", args=[item.pk]))
        self.assertContains(detail, "~80")
        self.assertContains(detail, "Crate 4")
        self.assertContains(detail, "Hardware")
        self.assertContains(detail, "Sternwarte 2026")

    def test_locations_page_and_add_place(self):
        self.client.login(username="writer", password="x")
        resp = self.client.get(reverse("inventory:locations"))
        self.assertContains(resp, "Observatory")
        self.assertContains(resp, "Box A")
        resp = self.client.post(
            reverse("inventory:location_add_room"),
            {"name": "PRA"},
        )
        self.assertEqual(resp.status_code, 302)
        pra = Location.objects.get(name="PRA", parent=None)
        resp = self.client.post(
            reverse("inventory:location_add_place"),
            {"room": pra.pk, "name": "2a"},
        )
        self.assertEqual(resp.status_code, 302)
        place = Location.objects.get(name="2a", parent=pra)
        self.assertEqual(place.path_display(), "PRA / 2a")

    def test_rename_room_and_remove_place(self):
        item = Item.objects.create(
            name="Eyepiece",
            location=self.box,
            created_by=self.user,
            updated_by=self.user,
        )
        self.client.login(username="writer", password="x")
        resp = self.client.get(reverse("inventory:locations"))
        self.assertContains(resp, "Rename")
        self.assertContains(resp, "Remove")

        resp = self.client.post(
            reverse("inventory:location_rename_room", args=[self.loc.pk]),
            {"name": "Sternwarte"},
        )
        self.assertEqual(resp.status_code, 302)
        self.loc.refresh_from_db()
        self.assertEqual(self.loc.name, "Sternwarte")
        item.refresh_from_db()
        self.assertEqual(item.location.path_display(), "Sternwarte / Box A")

        clash = Location.objects.create(name="Lab")
        resp = self.client.post(
            reverse("inventory:location_rename_room", args=[self.loc.pk]),
            {"name": "lab"},
        )
        self.assertEqual(resp.status_code, 302)
        self.loc.refresh_from_db()
        self.assertEqual(self.loc.name, "Sternwarte")
        self.assertTrue(Location.objects.filter(pk=clash.pk, name="Lab").exists())

        empty = Location.objects.create(name="Shelf", parent=self.loc)
        resp = self.client.post(
            reverse("inventory:location_delete_place", args=[empty.pk]),
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Location.objects.filter(pk=empty.pk).exists())

        resp = self.client.post(
            reverse("inventory:location_delete_place", args=[self.box.pk]),
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Location.objects.filter(pk=self.box.pk).exists())
        item.refresh_from_db()
        self.assertEqual(item.location_id, self.loc.pk)
        self.assertEqual(item.location.path_display(), "Sternwarte")

    def test_reader_cannot_rename_or_remove_locations(self):
        self.client.login(username="reader", password="x")
        resp = self.client.get(reverse("inventory:locations"))
        self.assertContains(resp, "Observatory")
        self.assertNotContains(resp, "Rename")
        self.assertNotContains(resp, "Remove")
        resp = self.client.post(
            reverse("inventory:location_rename_room", args=[self.loc.pk]),
            {"name": "Nope"},
        )
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post(
            reverse("inventory:location_delete_place", args=[self.box.pk]),
        )
        self.assertEqual(resp.status_code, 403)
        self.loc.refresh_from_db()
        self.assertEqual(self.loc.name, "Observatory")
        self.assertTrue(Location.objects.filter(pk=self.box.pk).exists())

    def test_item_form_selects_existing_locations_only(self):
        self.client.login(username="writer", password="x")
        resp = self.client.get(reverse("inventory:item_create"))
        self.assertContains(resp, 'id="id_room"')
        self.assertContains(resp, 'id="id_place"')
        self.assertContains(resp, reverse("inventory:locations"))
        self.assertNotContains(resp, "room_name")
        self.assertNotContains(resp, "place_name")

        before = Location.objects.count()
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "Orphan item",
                "room_name": "Brand new hall",
                "place_name": "Shelf Z",
                "quantity": 1,
                "category_1": "Misc",
                "description": "",
                "comment": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Item.objects.filter(name="Orphan item").exists())
        self.assertEqual(Location.objects.count(), before)
        self.assertFalse(Location.objects.filter(name="Brand new hall").exists())

        other = Location.objects.create(name="Workshop")
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "Mismatched place",
                "room": other.pk,
                "place": self.box.pk,
                "quantity": 1,
                "category_1": "Misc",
                "description": "",
                "comment": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Item.objects.filter(name="Mismatched place").exists())
        self.assertContains(resp, "Place must belong to the selected room.")


class LabelPngTests(TestCase):
    def test_silhouette_keeps_mm_aspect_ratio(self):
        scale = None
        boxes = {}
        for size in LABEL_SIZES.values():
            if size.layout == "cable":
                continue
            style = size.sil_box_style
            w = float(style.split("width:")[1].split("rem")[0])
            h = float(style.split("height:")[1].split("rem")[0])
            boxes[size.key] = (w, h)
            self.assertAlmostEqual(w / h, size.width_mm / size.height_mm, places=3)
            if scale is None:
                scale = w / size.width_mm
            else:
                self.assertAlmostEqual(w / size.width_mm, scale, places=3, msg=size.key)
        large_w, large_h = boxes["50x80"]
        med_w, med_h = boxes["40x30"]
        self.assertGreater(large_w, med_w)
        self.assertGreater(large_h, med_h)
        self.assertGreater(boxes["40x30"][1], boxes["40x20"][1])
        self.assertGreater(boxes["40x20"][0], boxes["30x20"][0])

    def test_silhouette_css_classes_match_box_style(self):
        css = Path("static/app.css").read_text()

        def css_box(selector: str) -> tuple[float, float]:
            match = re.search(
                rf"(?m)^{re.escape(selector)} \{{[^}}]*width:\s*([\d.]+)rem;[^}}]*height:\s*([\d.]+)rem;",
                css,
            )
            self.assertIsNotNone(match, selector)
            return float(match.group(1)), float(match.group(2))

        for size in LABEL_SIZES.values():
            if size.layout == "cable":
                continue
            w, h = css_box(f".label-sil-{size.key}")
            sw = float(size.sil_box_style.split("width:")[1].split("rem")[0])
            sh = float(size.sil_box_style.split("height:")[1].split("rem")[0])
            self.assertAlmostEqual(w, sw, places=3, msg=size.key)
            self.assertAlmostEqual(h, sh, places=3, msg=size.key)
        for name, mm in (("flag", CABLE_FLAG_MM), ("tab", CABLE_TAB_MM)):
            w, h = css_box(f".label-sil-{name}")
            sw, sh = sil_rem(*mm)
            self.assertAlmostEqual(w, sw, places=3, msg=name)
            self.assertAlmostEqual(h, sh, places=3, msg=name)

    def test_all_presets_match_pixel_size(self):
        for size in LABEL_SIZES.values():
            png = render_label_png(
                "http://testserver/i/1/",
                "Camera body",
                "#0001",
                "Observatory / Box A",
                size,
            )
            img = Image.open(BytesIO(png))
            self.assertEqual(
                img.size,
                (size.width_px, size.height_px),
                msg=size.key,
            )
            dpi = img.info.get("dpi")
            self.assertIsNotNone(dpi, msg=size.key)
            self.assertAlmostEqual(dpi[0], DPI, delta=1, msg=size.key)
            self.assertNotEqual(img.mode, "1", msg=size.key)

    def test_rectangular_labels_keep_white_margin(self):
        margins = {
            "large": MARGIN_LARGE_MM,
            "medium": MARGIN_MEDIUM_MM,
            "compact": MARGIN_COMPACT_MM,
        }
        for size in LABEL_SIZES.values():
            if size.layout == "cable":
                continue
            png = render_label_png(
                "http://testserver/i/1/",
                "Camera body",
                "#0001",
                "Observatory / Box A",
                size,
            )
            img = Image.open(BytesIO(png)).convert("RGB")
            pad = max(1, mm_to_px(margins[size.layout]) - 1)
            white = (255, 255, 255)
            width, height = img.size
            for x in (0, width - 1):
                for y in range(height):
                    self.assertEqual(img.getpixel((x, y)), white, msg=size.key)
            for y in (0, height - 1):
                for x in range(width):
                    self.assertEqual(img.getpixel((x, y)), white, msg=size.key)
            self.assertEqual(img.getpixel((pad, pad)), white, msg=size.key)

    def test_medium_qr_fills_printable_height(self):
        size = LABEL_SIZES["40x30"]
        pad = mm_to_px(MARGIN_MEDIUM_MM)
        qr_box = size.height_px - 2 * pad
        png = render_label_png(
            "https://polaris.astro.physik.uni-potsdam.de/inventory/i/12/",
            "Canon EOS 6D body with battery grip and a very long extra name",
            "#0012",
            "",
            size,
        )
        img = Image.open(BytesIO(png)).convert("RGB")
        x = pad + qr_box // 2
        blacks = sum(
            1
            for y in range(pad, pad + qr_box)
            if img.getpixel((x, y))[0] < 128
        )
        self.assertGreater(blacks, qr_box // 5, msg="QR should fill printable height")
        # Inventory number is required even when the name is truncated.
        col_x = pad + qr_box + mm_to_px(2.0)
        text_x = col_x + (size.width_px - col_x - pad) // 2
        text_blacks = sum(
            1
            for y in range(pad, pad + qr_box)
            if img.getpixel((min(text_x, img.size[0] - 1), y))[0] < 128
        )
        self.assertGreater(text_blacks, 10)

    def test_code128_is_deterministic_and_rejects_non_ascii(self):
        self.assertEqual(code128_bits("#0001"), code128_bits("#0001"))
        self.assertGreater(len(code128_bits("#0001")), 20)
        with self.assertRaises(ValueError):
            code128_bits("ä")

    def test_cable_flag_geometry(self):
        """The page is the flag only: two faces, the second upside down."""
        size = LABEL_SIZES["cable-flag"]
        self.assertEqual((size.width_mm, size.height_mm), (45, 30))
        for code in (CODE_QR, CODE_BARCODE):
            png = render_label_png("http://testserver/i/7/", "Patch cable", "#0007", "", size, code=code)
            img = Image.open(BytesIO(png)).convert("L")
            face_h = mm_to_px(15)
            flag_h = mm_to_px(30)
            face_a = img.crop((0, 0, img.width, face_h - 1))
            face_b = img.crop((0, face_h + 1, img.width, flag_h)).rotate(180)
            self.assertIsNotNone(face_a.point(lambda v: 255 if v < 128 else 0).getbbox(), code)
            # Face B is face A turned 180° (fold line excluded).
            diff = sum(
                1 for a, b in zip(face_a.getdata(), face_b.crop((0, 0, *face_a.size)).getdata())
                if (a < 128) != (b < 128)
            )
            self.assertLess(diff, face_a.width * 3, code)
            self.assertEqual(img.height, flag_h, code)

    def test_cable_flag_codes_are_large_enough_to_scan(self):
        size = LABEL_SIZES["cable-flag"]
        url = "https://ostinv.astro.physik.uni-potsdam.de/i/1042/"
        for code, min_w in ((CODE_QR, mm_to_px(10)), (CODE_BARCODE, mm_to_px(30))):
            png = render_label_png(url, "Patch cable", "#1042", "", size, code=code, barcode_data="#1042")
            face = Image.open(BytesIO(png)).convert("L").crop((0, 0, size.width_px, mm_to_px(15) - 1))
            if code == CODE_QR:
                box = face.crop((0, 0, mm_to_px(13.5), face.height))
            else:
                box = face.crop((0, 0, face.width, mm_to_px(7)))
            ink = box.point(lambda v: 255 if v < 128 else 0).getbbox()
            self.assertGreaterEqual(ink[2] - ink[0], min_w, code)

    def test_fonts_scale_even_without_dejavu(self):
        from inventory import labels

        small, large = labels._font(10), labels._font(40)
        self.assertGreater(
            large.getbbox("#0042")[3] - large.getbbox("#0042")[1],
            2 * (small.getbbox("#0042")[3] - small.getbbox("#0042")[1]),
        )

    def test_compact_and_cable_default_to_barcode(self):
        self.assertEqual(LABEL_SIZES["30x20"].default_code, CODE_BARCODE)
        self.assertEqual(LABEL_SIZES["40x20"].default_code, CODE_BARCODE)
        self.assertEqual(LABEL_SIZES["cable-flag"].default_code, CODE_BARCODE)
        self.assertEqual(LABEL_SIZES["40x30"].default_code, CODE_QR)
        self.assertEqual(LABEL_SIZES["50x80"].default_code, CODE_QR)

    def test_barcode_presets_match_pixel_size(self):
        for size in LABEL_SIZES.values():
            png = render_label_png(
                "http://testserver/i/1/",
                "Camera body",
                "#0001",
                "Observatory / Box A",
                size,
                code=CODE_BARCODE,
                barcode_data="#0001",
            )
            img = Image.open(BytesIO(png))
            self.assertEqual(
                img.size,
                (size.width_px, size.height_px),
                msg=size.key,
            )


class ScanLookupTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.reader = User.objects.create_user(
            username="reader", password="x", is_student=True
        )
        self.room = Location.objects.create(name="Lab")
        self.item = Item.objects.create(
            name="Scope", location=self.room, created_by=self.user, updated_by=self.user
        )
        self.client = Client()

    def _lookup(self, q):
        return self.client.get(reverse("inventory:scan_lookup"), {"q": q})

    def test_anonymous_is_redirected(self):
        resp = self._lookup("#0001")
        self.assertEqual(resp.status_code, 302)

    def test_inventory_number_and_qr_path(self):
        self.client.login(username="writer", password="x")
        for q in (
            self.item.inventory_number,
            str(self.item.pk),
            f"]C1{self.item.inventory_number}",
            f"https://example.edu/inventory/i/{self.item.pk}/",
        ):
            resp = self._lookup(q)
            self.assertEqual(resp.status_code, 200, q)
            data = resp.json()
            self.assertEqual(data["kind"], "item")
            self.assertEqual(data["id"], self.item.pk)
            self.assertEqual(data["url"], reverse("inventory:item_detail", args=[self.item.pk]))
            self.assertEqual(data["short_url"], reverse("item_short", args=[self.item.pk]))

    def test_location_code(self):
        self.client.login(username="writer", password="x")
        resp = self._lookup(f"L{self.room.pk}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["kind"], "location")
        self.assertEqual(data["url"], reverse("inventory:location_detail", args=[self.room.pk]))
        self.assertEqual(data["short_url"], reverse("location_short", args=[self.room.pk]))

    def test_unknown_is_404(self):
        self.client.login(username="writer", password="x")
        resp = self._lookup("no-such-label")
        self.assertEqual(resp.status_code, 404)

    def test_reader_can_lookup(self):
        self.client.login(username="reader", password="x")
        resp = self._lookup(self.item.inventory_number)
        self.assertEqual(resp.status_code, 200)


class StocktakeFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.reader = User.objects.create_user(
            username="reader", password="x", is_student=True
        )
        self.room = Location.objects.create(name="Observatory")
        self.place = Location.objects.create(name="Box A", parent=self.room)
        self.other = Location.objects.create(name="Workshop")
        self.here = Item.objects.create(
            name="Eyepiece",
            location=self.place,
            created_by=self.user,
            updated_by=self.user,
        )
        self.missing = Item.objects.create(
            name="Filter",
            location=self.place,
            created_by=self.user,
            updated_by=self.user,
        )
        self.elsewhere = Item.objects.create(
            name="Mount",
            location=self.other,
            created_by=self.user,
            updated_by=self.user,
        )
        self.client = Client()

    def test_reader_cannot_start_stocktake(self):
        self.client.login(username="reader", password="x")
        resp = self.client.get(reverse("inventory:stocktake"))
        self.assertEqual(resp.status_code, 403)

    def test_scan_short_urls_and_finish_report(self):
        self.client.login(username="writer", password="x")
        resp = self.client.post(
            reverse("inventory:stocktake"),
            {"scope_location": str(self.room.pk)},
        )
        self.assertEqual(resp.status_code, 302)
        stocktake_pk = int(resp["Location"].rstrip("/").split("/")[-1])

        resp = self.client.get(reverse("location_short", args=[self.place.pk]))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], reverse("inventory:stocktake_detail", args=[stocktake_pk]))

        resp = self.client.get(reverse("item_short", args=[self.here.pk]))
        self.assertEqual(resp.status_code, 302)
        self.here.refresh_from_db()
        self.assertIsNotNone(self.here.last_seen_at)

        resp = self.client.get(reverse("item_short", args=[self.elsewhere.pk]))
        self.assertEqual(resp.status_code, 302)

        resp = self.client.get(reverse("inventory:item_detail", args=[self.missing.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(
            StocktakeScan.objects.filter(stocktake_id=stocktake_pk, item=self.missing).exists()
        )

        resp = self.client.post(reverse("inventory:stocktake_finish", args=[stocktake_pk]))
        self.assertEqual(resp.status_code, 302)
        report = self.client.get(reverse("inventory:stocktake_detail", args=[stocktake_pk]))
        self.assertContains(report, "Eyepiece")
        self.assertContains(report, "Not found")
        self.assertContains(report, "Filter")
        self.assertContains(report, "Found elsewhere")
        self.assertContains(report, "Mount")
        self.assertContains(report, "Move here")

        scan = StocktakeScan.objects.get(stocktake_id=stocktake_pk, item=self.elsewhere)
        resp = self.client.post(
            reverse("inventory:stocktake_move_here", args=[stocktake_pk, scan.pk])
        )
        self.assertEqual(resp.status_code, 302)
        self.elsewhere.refresh_from_db()
        self.assertEqual(self.elsewhere.location_id, self.place.pk)


class InstalledInTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.lab = Location.objects.create(name="Lab")
        self.dome = Location.objects.create(name="Dome")
        self.scope = Item.objects.create(
            name="Telescope",
            location=self.lab,
            created_by=self.user,
            updated_by=self.user,
        )
        self.camera = Item.objects.create(
            name="Camera",
            location=self.dome,
            created_by=self.user,
            updated_by=self.user,
        )
        self.client = Client()
        self.client.login(username="writer", password="x")

    def test_form_installs_item_and_copies_host_location(self):
        resp = self.client.post(
            reverse("inventory:item_edit", args=[self.camera.pk]),
            {
                "name": "Camera",
                "quantity": 1,
                "category_1": "Imaging",
                "installed_in": self.scope.pk,
                "description": "",
                "comment": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.camera.refresh_from_db()
        self.assertEqual(self.camera.installed_in_id, self.scope.pk)
        self.assertEqual(self.camera.location_id, self.lab.pk)

    def test_create_installed_item_without_room(self):
        resp = self.client.post(
            reverse("inventory:item_create"),
            {
                "name": "Guide camera",
                "quantity": 1,
                "category_1": "Imaging",
                "installed_in": self.scope.pk,
                "description": "",
                "comment": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        item = Item.objects.get(name="Guide camera")
        self.assertEqual(item.installed_in_id, self.scope.pk)
        self.assertEqual(item.location_id, self.lab.pk)

    def test_host_location_change_cascades_to_nested_parts(self):
        self.camera.installed_in = self.scope
        self.camera.save()
        sensor = Item.objects.create(
            name="Sensor",
            location=self.dome,
            created_by=self.user,
            updated_by=self.user,
            installed_in=self.camera,
        )
        sensor.refresh_from_db()
        self.assertEqual(sensor.location_id, self.lab.pk)
        self.scope.location = self.dome
        self.scope.save()
        self.camera.refresh_from_db()
        sensor.refresh_from_db()
        self.assertEqual(self.camera.location_id, self.dome.pk)
        self.assertEqual(sensor.location_id, self.dome.pk)

    def test_cycle_and_self_install_rejected(self):
        from django.core.exceptions import ValidationError
        from django.db.models.deletion import ProtectedError

        self.camera.installed_in = self.scope
        self.camera.save()
        self.scope.installed_in = self.camera
        with self.assertRaises(ValidationError):
            self.scope.full_clean()
        self.scope.installed_in = self.scope
        with self.assertRaises(ValidationError):
            self.scope.full_clean()
        self.scope.installed_in = None
        with self.assertRaises(ProtectedError):
            self.scope.delete()

    def test_detail_list_and_search(self):
        self.camera.installed_in = self.scope
        self.camera.save()
        detail = self.client.get(reverse("inventory:item_detail", args=[self.camera.pk]))
        self.assertContains(detail, "Mounted on")
        self.assertContains(detail, self.scope.inventory_number)
        self.assertContains(detail, "Telescope")
        host = self.client.get(reverse("inventory:item_detail", args=[self.scope.pk]))
        self.assertContains(host, "Mounted here")
        self.assertContains(host, "Camera")
        listing = self.client.get(reverse("inventory:search"))
        self.assertContains(listing, "mounted on")
        found = self.client.get(reverse("inventory:search"), {"q": "Telescope"})
        self.assertContains(found, "Camera")
        create = self.client.get(reverse("inventory:item_create"))
        self.assertContains(create, "Mounted on")
        self.assertContains(create, "Not mounted on another item")
        self.assertContains(create, "data-host-search")

    def test_edit_form_does_not_list_all_hosts(self):
        extra = Item.objects.create(
            name="Mount",
            location=self.lab,
            created_by=self.user,
            updated_by=self.user,
        )
        edit = self.client.get(reverse("inventory:item_edit", args=[self.camera.pk]))
        self.assertContains(edit, "data-host-search")
        self.assertNotContains(edit, "Telescope")
        self.assertNotContains(edit, extra.inventory_number)
        detail = self.client.get(reverse("inventory:item_detail", args=[self.camera.pk]))
        self.assertContains(detail, "Mount on…")
        self.assertContains(detail, "install-in-dialog")
        self.assertContains(detail, "data-host-scan")
        self.assertContains(detail, "data-host-camera")

    def test_host_lookup_excludes_self_and_matches_name(self):
        resp = self.client.get(
            reverse("inventory:item_host_lookup"),
            {"q": "Tele", "exclude": str(self.camera.pk)},
        )
        self.assertEqual(resp.status_code, 200)
        labels = [row["label"] for row in resp.json()["results"]]
        self.assertTrue(any("Telescope" in label for label in labels))
        self.assertFalse(any("Camera" in label for label in labels))
        hidden = self.client.get(
            reverse("inventory:item_host_lookup"),
            {"q": "Tele", "exclude": str(self.scope.pk)},
        )
        self.assertFalse(
            any(row["id"] == self.scope.pk for row in hidden.json()["results"])
        )

    def test_install_endpoint_links_and_unlinks(self):
        resp = self.client.post(
            reverse("inventory:item_install", args=[self.camera.pk]),
            {"installed_in": self.scope.pk},
        )
        self.assertEqual(resp.status_code, 302)
        self.camera.refresh_from_db()
        self.assertEqual(self.camera.installed_in_id, self.scope.pk)
        self.assertEqual(self.camera.location_id, self.lab.pk)
        clear = self.client.post(
            reverse("inventory:item_install", args=[self.camera.pk]),
            {"installed_in": ""},
        )
        self.assertEqual(clear.status_code, 302)
        self.camera.refresh_from_db()
        self.assertIsNone(self.camera.installed_in_id)

    def test_reader_cannot_lookup_hosts(self):
        self.client.logout()
        User.objects.create_user(username="reader", password="x", is_student=True)
        self.client.login(username="reader", password="x")
        resp = self.client.get(reverse("inventory:item_host_lookup"), {"q": "Tele"})
        self.assertEqual(resp.status_code, 403)


class SplitOffTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.lab = Location.objects.create(name="Lab")
        self.shelf = Location.objects.create(name="Shelf 2", parent=self.lab)
        self.dome = Location.objects.create(name="Dome")
        self.crate = Item.objects.create(
            name="Crate 4",
            is_container=True,
            location=self.shelf,
            created_by=self.user,
            updated_by=self.user,
        )
        self.cables = Item.objects.create(
            name="BNC cable",
            notes="1 m, 50 ohm",
            quantity=5,
            stored_in=self.crate,
            location=self.shelf,
            created_by=self.user,
            updated_by=self.user,
        )
        self.cables.categories.add(Category.objects.create(name="Cables"))
        self.scope = Item.objects.create(
            name="Telescope",
            location=self.dome,
            created_by=self.user,
            updated_by=self.user,
        )
        self.client = Client()
        self.client.login(username="writer", password="x")

    def test_detail_offers_split_only_for_several_units(self):
        detail = self.client.get(reverse("inventory:item_detail", args=[self.cables.pk]))
        self.assertContains(detail, "Split off…")
        self.assertContains(detail, 'id="id_split-installed_in"')
        self.assertContains(detail, 'data-room-select="id_split-room"')
        single = self.client.get(reverse("inventory:item_detail", args=[self.scope.pk]))
        self.assertNotContains(single, "Split off…")

    def test_split_to_location(self):
        resp = self.client.post(
            reverse("inventory:item_split", args=[self.cables.pk]),
            {"split-quantity": 2, "split-room": self.dome.pk, "split-place": ""},
        )
        part = Item.objects.exclude(pk__in=[self.cables.pk, self.scope.pk, self.crate.pk]).get()
        self.assertRedirects(resp, reverse("inventory:item_detail", args=[part.pk]))
        self.cables.refresh_from_db()
        self.assertEqual(self.cables.quantity, 3)
        self.assertEqual(part.quantity, 2)
        self.assertEqual(part.name, "BNC cable")
        self.assertTrue(part.notes.startswith("1 m, 50 ohm\n\n"))
        self.assertEqual(part.location_id, self.dome.pk)
        self.assertIsNone(part.stored_in_id)
        self.assertIn(f"Split off from {self.cables.inventory_number}.", part.notes)
        self.assertEqual([c.name for c in part.categories.all()], ["Cables"])

    def test_split_and_mount_one_unit(self):
        resp = self.client.post(
            reverse("inventory:item_split", args=[self.cables.pk]),
            {"split-quantity": 1, "split-installed_in": self.scope.pk},
        )
        self.assertEqual(resp.status_code, 302)
        part = Item.objects.get(installed_in=self.scope)
        self.assertEqual(part.quantity, 1)
        self.assertEqual(part.location_id, self.dome.pk)
        self.cables.refresh_from_db()
        self.assertEqual(self.cables.quantity, 4)
        self.assertIsNotNone(self.cables.unit_group)
        self.assertEqual(part.unit_group, self.cables.unit_group)
        detail = self.client.get(reverse("inventory:item_detail", args=[self.cables.pk]))
        self.assertContains(detail, part.inventory_number)
        self.assertContains(detail, "5 units in total")

    def test_split_rejects_all_units_and_missing_target(self):
        for data in (
            {"split-quantity": 5, "split-room": self.dome.pk},
            {"split-quantity": 1},
        ):
            resp = self.client.post(
                reverse("inventory:item_split", args=[self.cables.pk]), data
            )
            self.assertRedirects(
                resp, reverse("inventory:item_detail", args=[self.cables.pk])
            )
        self.cables.refresh_from_db()
        self.assertEqual(self.cables.quantity, 5)
        self.assertEqual(Item.objects.count(), 3)

    def test_split_blocked_while_on_loan(self):
        from datetime import date

        Loan.objects.create(
            item=self.cables,
            borrower_name="Ada",
            due_date=date(2030, 1, 1),
            recorded_by=self.user,
        )
        self.client.post(
            reverse("inventory:item_split", args=[self.cables.pk]),
            {"split-quantity": 1, "split-room": self.dome.pk},
        )
        self.cables.refresh_from_db()
        self.assertEqual(self.cables.quantity, 5)

    def test_split_copies_photo_into_own_file(self):
        from tempfile import TemporaryDirectory

        from django.core.files.base import ContentFile
        from django.test import override_settings

        buf = BytesIO()
        Image.new("RGB", (12, 12), "blue").save(buf, format="JPEG")
        with TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=tmp):
            self.cables.photo.save("cable.jpg", ContentFile(buf.getvalue()))
            part = self.cables.split_off(1, self.user, location=self.dome)
            self.assertTrue(part.photo)
            self.assertNotEqual(part.photo.name, self.cables.photo.name)
            self.assertTrue(part.photo.storage.exists(part.photo.name))


class StocktakeCountTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.room = Location.objects.create(name="Lab")
        self.cables = Item.objects.create(
            name="BNC cable",
            quantity=5,
            location=self.room,
            created_by=self.user,
            updated_by=self.user,
        )
        self.screws = Item.objects.create(
            name="M4 screws",
            quantity=100,
            quantity_is_approximate=True,
            location=self.room,
            created_by=self.user,
            updated_by=self.user,
        )
        self.eyepiece = Item.objects.create(
            name="Eyepiece",
            location=self.room,
            created_by=self.user,
            updated_by=self.user,
        )
        self.client = Client()
        self.client.login(username="writer", password="x")
        resp = self.client.post(
            reverse("inventory:stocktake"), {"scope_location": str(self.room.pk)}
        )
        self.stocktake_pk = int(resp["Location"].rstrip("/").split("/")[-1])
        self.client.get(reverse("location_short", args=[self.room.pk]))

    def _scan(self, item):
        self.client.get(reverse("item_short", args=[item.pk]))
        return StocktakeScan.objects.get(stocktake_id=self.stocktake_pk, item=item)

    def _detail(self):
        return self.client.get(
            reverse("inventory:stocktake_detail", args=[self.stocktake_pk])
        )

    def test_scan_of_multi_unit_item_asks_for_count(self):
        scan = self._scan(self.cables)
        self.assertEqual(scan.expected_quantity, 5)
        self.assertIsNone(scan.counted_quantity)
        single = self._scan(self.eyepiece)
        self.assertFalse(single.needs_count)
        detail = self._detail()
        self.assertContains(detail, "Count the units below.")
        self.assertContains(detail, "All 5 here")
        self.assertContains(
            detail, reverse("inventory:stocktake_count", args=[self.stocktake_pk, scan.pk])
        )
        self.assertNotContains(
            detail, reverse("inventory:stocktake_count", args=[self.stocktake_pk, single.pk])
        )

    def test_confirm_all_units(self):
        scan = self._scan(self.cables)
        self.client.post(
            reverse("inventory:stocktake_count", args=[self.stocktake_pk, scan.pk]),
            {"all": "1"},
        )
        scan.refresh_from_db()
        self.assertEqual(scan.counted_quantity, 5)
        detail = self._detail()
        self.assertNotContains(detail, "All 5 here")
        self.assertNotContains(detail, "Quantity differs")

    def test_counted_difference_can_be_applied(self):
        scan = self._scan(self.cables)
        self.client.post(
            reverse("inventory:stocktake_count", args=[self.stocktake_pk, scan.pk]),
            {"counted": "3"},
        )
        detail = self._detail()
        self.assertContains(detail, "Quantity differs")
        self.assertContains(detail, "Update quantity")
        self.cables.refresh_from_db()
        self.assertEqual(self.cables.quantity, 5)
        self.client.post(
            reverse("inventory:stocktake_apply_count", args=[self.stocktake_pk, scan.pk])
        )
        self.cables.refresh_from_db()
        self.assertEqual(self.cables.quantity, 3)
        self.assertNotContains(self._detail(), "Quantity differs")

    def test_approximate_items_offer_estimate(self):
        scan = self._scan(self.screws)
        detail = self._detail()
        self.assertContains(detail, "Looks right")
        self.assertContains(detail, "New estimate for")
        self.client.post(
            reverse("inventory:stocktake_count", args=[self.stocktake_pk, scan.pk]),
            {"counted": "80"},
        )
        self.client.post(
            reverse("inventory:stocktake_apply_count", args=[self.stocktake_pk, scan.pk])
        )
        self.screws.refresh_from_db()
        self.assertEqual(self.screws.quantity, 80)
        self.assertTrue(self.screws.quantity_is_approximate)

    def test_zero_count_is_not_applied(self):
        scan = self._scan(self.cables)
        self.client.post(
            reverse("inventory:stocktake_count", args=[self.stocktake_pk, scan.pk]),
            {"counted": "0"},
        )
        self.client.post(
            reverse("inventory:stocktake_apply_count", args=[self.stocktake_pk, scan.pk])
        )
        self.cables.refresh_from_db()
        self.assertEqual(self.cables.quantity, 5)

    def test_invalid_count_is_rejected(self):
        scan = self._scan(self.cables)
        self.client.post(
            reverse("inventory:stocktake_count", args=[self.stocktake_pk, scan.pk]),
            {"counted": "-2"},
        )
        scan.refresh_from_db()
        self.assertIsNone(scan.counted_quantity)


class SameTypeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.lab = Location.objects.create(name="Lab")
        self.dome = Location.objects.create(name="Dome")

        def make(name, quantity=1, location=None, **extra):
            return Item.objects.create(
                name=name,
                quantity=quantity,
                location=location or self.lab,
                created_by=self.user,
                updated_by=self.user,
                **extra,
            )

        self.make = make
        self.stock = make("BNC cable", 4)
        self.scope = make("Telescope", location=self.dome)
        self.client = Client()
        self.client.login(username="writer", password="x")

    def _link(self, item, other):
        return self.client.post(
            reverse("inventory:item_same_type", args=[item.pk]),
            {"type-same_as": other.pk},
        )

    def test_link_existing_items_and_show_units(self):
        other = self.make("BNC cable", 2, location=self.dome)
        resp = self._link(other, self.stock)
        self.assertRedirects(resp, reverse("inventory:item_detail", args=[other.pk]))
        self.stock.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNotNone(self.stock.unit_group)
        self.assertEqual(self.stock.unit_group, other.unit_group)
        detail = self.client.get(reverse("inventory:item_detail", args=[self.stock.pk]))
        self.assertContains(detail, other.inventory_number)
        self.assertContains(detail, "Dome")
        self.assertContains(detail, "6 units in total")
        self.assertContains(detail, "Merge back…")

    def test_linking_joins_whole_groups(self):
        a, b = self.make("Adapter"), self.make("Adapter")
        c, d = self.make("Adapter"), self.make("Adapter")
        a.link_same_type(b)
        c.link_same_type(d)
        self._link(b, c)
        groups = set(Item.objects.filter(pk__in=[a.pk, b.pk, c.pk, d.pk]).values_list("unit_group", flat=True))
        self.assertEqual(len(groups), 1)
        self.assertIsNotNone(groups.pop())

    def test_cannot_link_to_itself(self):
        self._link(self.stock, self.stock)
        self.stock.refresh_from_db()
        self.assertIsNone(self.stock.unit_group)

    def test_remove_from_group_dissolves_pair(self):
        other = self.make("BNC cable", 2)
        self.stock.link_same_type(other)
        self.client.post(
            reverse("inventory:item_same_type", args=[other.pk]), {"remove": "1"}
        )
        self.stock.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNone(other.unit_group)
        self.assertIsNone(self.stock.unit_group)

    def test_merge_mounted_unit_back_into_stock(self):
        part = self.stock.split_off(1, self.user, installed_in=self.scope)
        detail = self.client.get(reverse("inventory:item_detail", args=[part.pk]))
        self.assertContains(detail, "Merge back…")
        self.assertContains(detail, f"{self.stock.inventory_number} · 3× · Lab")
        resp = self.client.post(
            reverse("inventory:item_merge", args=[part.pk]), {"merge-into": self.stock.pk}
        )
        self.assertRedirects(resp, reverse("inventory:item_detail", args=[self.stock.pk]))
        self.stock.refresh_from_db()
        part.refresh_from_db()
        self.assertEqual(self.stock.quantity, 4)
        self.assertFalse(part.is_active)
        self.assertIsNone(part.installed_in_id)
        self.assertIn(f"Merged into {self.stock.inventory_number}.", part.notes)
        detail = self.client.get(reverse("inventory:item_detail", args=[self.stock.pk]))
        self.assertNotContains(detail, "Merge back…")
        self.assertNotContains(detail, "units in total")

    def test_merge_refused_outside_group_or_while_lent(self):
        from datetime import date

        stranger = self.make("BNC cable", 2)
        resp = self.client.post(
            reverse("inventory:item_merge", args=[stranger.pk]), {"merge-into": self.stock.pk}
        )
        self.assertRedirects(resp, reverse("inventory:item_detail", args=[stranger.pk]))
        part = self.stock.split_off(1, self.user, location=self.dome)
        Loan.objects.create(
            item=part, borrower_name="Ada", due_date=date(2030, 1, 1), recorded_by=self.user
        )
        self.client.post(
            reverse("inventory:item_merge", args=[part.pk]), {"merge-into": self.stock.pk}
        )
        for item in (stranger, part):
            item.refresh_from_db()
            self.assertTrue(item.is_active)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 3)

    def test_merge_refused_while_parts_are_mounted_on_it(self):
        part = self.stock.split_off(1, self.user, location=self.dome)
        self.make("Clip", installed_in=part)
        with self.assertRaises(ValidationError):
            part.merge_into(self.stock, self.user)

    def test_reader_cannot_link_or_merge(self):
        other = self.make("BNC cable", 2)
        self.stock.link_same_type(other)
        User.objects.create_user(username="reader", password="x", is_student=True)
        self.client.login(username="reader", password="x")
        self.assertEqual(self._link(self.stock, self.scope).status_code, 403)
        resp = self.client.post(
            reverse("inventory:item_merge", args=[other.pk]), {"merge-into": self.stock.pk}
        )
        self.assertEqual(resp.status_code, 403)


class PhotoReductionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.item = Item.objects.create(
            name="Camera body",
            location=Location.objects.create(name="Lab"),
            created_by=self.user,
            updated_by=self.user,
        )
        self.client = Client()
        self.client.login(username="writer", password="x")

    def _noisy_jpeg(self, size=1200):
        # Random pixels compress badly, so the file is large for its dimensions.
        import os

        img = Image.frombytes("RGB", (size, size), os.urandom(size * size * 3))
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=95)
        return buf.getvalue()

    def test_oversize_photo_is_reduced_to_fit(self):
        from django.test import override_settings

        from inventory.images import process_item_photo

        data = self._noisy_jpeg()
        limit = len(data) // 4
        with override_settings(PHOTO_MAX_BYTES=limit, PHOTO_MAX_UPLOAD_BYTES=len(data)):
            processed = process_item_photo(
                SimpleUploadedFile("big.jpg", data, content_type="image/jpeg")
            )
        self.assertTrue(processed.was_reduced)
        self.assertLessEqual(processed.size, limit)
        processed.seek(0)
        with Image.open(processed) as img:
            self.assertEqual(img.format, "JPEG")

    def test_small_photo_is_not_marked_reduced(self):
        from inventory.images import process_item_photo

        processed = process_item_photo(
            SimpleUploadedFile("ok.jpg", self._noisy_jpeg(40), content_type="image/jpeg")
        )
        self.assertFalse(processed.was_reduced)

    def test_detail_upload_warns_when_reduced(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings

        data = self._noisy_jpeg()
        with TemporaryDirectory() as tmp, override_settings(
            MEDIA_ROOT=tmp,
            PHOTO_MAX_BYTES=len(data) // 4,
            PHOTO_MAX_UPLOAD_BYTES=len(data),
        ):
            resp = self.client.post(
                reverse("inventory:item_photo", args=[self.item.pk]),
                {"photo": SimpleUploadedFile("big.jpg", data, content_type="image/jpeg")},
                follow=True,
            )
            self.item.refresh_from_db()
            self.assertTrue(self.item.photo)
            self.assertLessEqual(self.item.photo.size, len(data) // 4)
        self.assertContains(resp, "had to be reduced")

    def test_photo_inputs_carry_size_limit_for_browser_reduction(self):
        detail = self.client.get(reverse("inventory:item_detail", args=[self.item.pk]))
        self.assertContains(detail, 'data-photo-max-bytes="5242880"')
        self.assertContains(detail, 'data-photo-max-dim="4096"')
        edit = self.client.get(reverse("inventory:item_edit", args=[self.item.pk]))
        self.assertContains(edit, 'data-photo-max-bytes="5242880"')
        self.assertContains(edit, "are reduced before upload")


class ItemPageLayoutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="writer", password="x", is_supervisor=True
        )
        self.item = Item.objects.create(
            name="M4 screws",
            quantity=5,
            location=Location.objects.create(name="Lab"),
            created_by=self.user,
            updated_by=self.user,
        )
        self.client = Client()
        self.client.login(username="writer", password="x")
        self.url = reverse("inventory:item_quantity", args=[self.item.pk])

    def _quantity(self):
        self.item.refresh_from_db()
        return self.item.quantity

    def test_quick_quantity_steps_and_typed_value(self):
        self.client.post(self.url, {"op": "plus", "quantity": "5"})
        self.assertEqual(self._quantity(), 6)
        self.client.post(self.url, {"op": "minus", "quantity": "6"})
        self.assertEqual(self._quantity(), 5)
        # Enter in the number field submits the first ("set") button.
        self.client.post(self.url, {"op": "set", "quantity": "12"})
        self.assertEqual(self._quantity(), 12)
        self.client.post(self.url, {"op": "plus", "quantity": "20"})
        self.assertEqual(self._quantity(), 21)

    def test_quick_quantity_never_drops_below_one(self):
        self.client.post(self.url, {"op": "set", "quantity": "1"})
        self.client.post(self.url, {"op": "minus", "quantity": "1"})
        self.assertEqual(self._quantity(), 1)
        self.client.post(self.url, {"op": "set", "quantity": "abc"})
        self.assertEqual(self._quantity(), 1)

    def test_htmx_request_gets_the_page_without_flash_message(self):
        resp = self.client.post(self.url, {"op": "plus", "quantity": "5"}, HTTP_HX_REQUEST="true", follow=True)
        self.assertContains(resp, 'id="quantity-cell"')
        self.assertNotContains(resp, "Quantity set to")

    def test_reader_cannot_change_quantity(self):
        User.objects.create_user(username="reader", password="x", is_student=True)
        self.client.login(username="reader", password="x")
        self.assertEqual(self.client.post(self.url, {"op": "plus"}).status_code, 403)
        self.assertEqual(self._quantity(), 5)
        page = self.client.get(reverse("inventory:item_detail", args=[self.item.pk]))
        self.assertNotContains(page, "qty-stepper")

    def test_detail_hides_empty_fields_and_groups_actions(self):
        page = self.client.get(reverse("inventory:item_detail", args=[self.item.pk]))
        self.assertContains(page, "qty-stepper")
        self.assertContains(page, "action-menu")
        self.assertContains(page, "Same type as…")
        for empty in ("<dt>Mounted on</dt>", "<dt>Stored in</dt>", "<dt>Same type</dt>", "<dt>Project</dt>", "<dt>Comment</dt>"):
            self.assertNotContains(page, empty)
        self.assertNotContains(page, "Link…")
