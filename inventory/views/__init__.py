from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, OrderBy, Prefetch, Q
from django.db.models.functions import Lower
from django.db.models.deletion import ProtectedError
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DetailView, ListView, UpdateView

from accounts.permissions import (
    ReadRequiredMixin,
    WriteRequiredMixin,
    user_can_delete,
    user_can_see_inactive,
    user_can_see_loan_pii,
    user_can_write,
    write_required,
)
from inventory.forms import (
    BorrowingForm,
    InstalledInForm,
    ItemForm,
    LoanForm,
    MergeItemForm,
    MoveContentsForm,
    PlaceForm,
    RoomForm,
    SameTypeForm,
    SplitItemForm,
    StoredInForm,
)
from inventory.images import process_item_photo
from inventory.labels import (
    LABEL_CODE_SESSION_KEY,
    LABEL_SIZE_LIST,
    LABEL_SIZE_SESSION_KEY,
    DEFAULT_SIZE_KEY,
    get_label_code,
    get_label_size,
)
from inventory.models import Borrowing, Category, Item, Loan, Location, Project
from inventory.policy import visible_items
from inventory.search import _inventory_number_q, filter_items
from inventory.stocktake import get_open_stocktake, record_item_scan, set_active_stocktake


def _item_form_catalogs():
    return {
        "categories": Category.objects.all(),
        "projects": Project.objects.all(),
    }


def active_containers():
    return (
        Item.objects.filter(is_active=True, is_container=True)
        .select_related("location", "location__parent")
        .order_by("name", "pk")
    )


class SearchView(ReadRequiredMixin, ListView):
    model = Item
    template_name = "inventory/search.html"
    context_object_name = "items"
    paginate_by = 25

    def get_queryset(self):
        qs = Item.objects.select_related(
            "location", "location__parent", "project", "installed_in", "stored_in"
        ).prefetch_related(
            "categories",
            Prefetch(
                "loans",
                queryset=Loan.objects.filter(returned_at__isnull=True),
                to_attr="open_loans",
            ),
            Prefetch(
                "borrowings",
                queryset=Borrowing.objects.filter(returned_at__isnull=True),
                to_attr="open_borrowings",
            ),
        )
        return filter_items(
            qs,
            q=self.request.GET.get("q", ""),
            category=self.request.GET.get("category", ""),
            location=self.request.GET.get("location", ""),
            project=self.request.GET.get("project", ""),
            container=self.request.GET.get("container", ""),
            on_loan=self.request.GET.get("on_loan") == "1",
            borrowed=self.request.GET.get("borrowed") == "1",
            missing=self.request.GET.get("missing") == "1",
            include_inactive=self.request.GET.get("inactive") == "1"
            and user_can_see_inactive(self.request.user),
        )

    def get_template_names(self):
        if self.request.headers.get("HX-Request"):
            return ["inventory/partials/search_results.html"]
        return [self.template_name]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["q"] = self.request.GET.get("q", "")
        ctx["selected_category"] = self.request.GET.get("category", "")
        ctx["selected_location"] = self.request.GET.get("location", "")
        ctx["selected_project"] = self.request.GET.get("project", "")
        ctx["selected_container"] = self.request.GET.get("container", "")
        ctx["on_loan"] = self.request.GET.get("on_loan") == "1"
        ctx["borrowed"] = self.request.GET.get("borrowed") == "1"
        ctx["missing"] = self.request.GET.get("missing") == "1"
        ctx["categories"] = Category.objects.all()
        ctx["location_groups"] = Location.grouped()
        ctx["projects"] = Project.objects.all()
        ctx["containers"] = active_containers()
        return ctx


class ItemDetailView(ReadRequiredMixin, DetailView):
    model = Item
    template_name = "inventory/item_detail.html"
    context_object_name = "item"

    def get_queryset(self):
        return visible_items(
            self.request.user,
            Item.objects.select_related(
                "location",
                "location__parent",
                "project",
                "created_by",
                "updated_by",
                "installed_in",
                "stored_in",
            ).prefetch_related("categories", "loans__recorded_by", "installed_parts"),
        )

    def get(self, request, *args, **kwargs):
        if (
            getattr(request.resolver_match, "url_name", "") == "item_short"
            and user_can_write(request.user)
        ):
            stocktake = get_open_stocktake(request)
            if stocktake:
                self.object = self.get_object()
                record_item_scan(stocktake, self.object, request.user)
                set_active_stocktake(request, stocktake)
                note = " Count the units below." if self.object.quantity > 1 else ""
                if self.object.is_container:
                    note += " Now counting inside it; scan a location label to leave it."
                messages.success(
                    request,
                    f"Recorded {self.object.inventory_number} {self.object.name}.{note}",
                )
                return redirect("inventory:stocktake_detail", pk=stocktake.pk)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["loan_form"] = LoanForm()
        ctx["borrow_form"] = BorrowingForm()
        ctx["borrowing"] = self.object.current_borrowing
        ctx["loans"] = self.object.loans.all()
        ctx["label_sizes"] = LABEL_SIZE_LIST
        ctx["selected_size"] = self.request.session.get(
            LABEL_SIZE_SESSION_KEY, DEFAULT_SIZE_KEY
        )
        ctx["selected_code"] = get_label_code(
            self.request.session.get(LABEL_CODE_SESSION_KEY),
            get_label_size(ctx["selected_size"]),
        )
        ctx["install_form"] = InstalledInForm(item=self.object)
        ctx["store_form"] = StoredInForm(item=self.object)
        if self.object.is_container:
            ctx["move_form"] = MoveContentsForm(item=self.object)
            ctx["contents"] = list(
                self.object.contents.filter(is_active=True)
                .select_related("location", "location__parent")
                .prefetch_related("installed_parts")
                .order_by("name", "pk")
            )
        ctx["split_form"] = SplitItemForm(item=self.object)
        ctx["same_type_form"] = SameTypeForm(item=self.object)
        ctx["merge_form"] = MergeItemForm(item=self.object)
        same_type = list(
            self.object.same_type_items().select_related(
                "location", "location__parent", "installed_in"
            )
        )
        ctx["same_type_items"] = same_type
        ctx["same_type_total"] = self.object.quantity + sum(i.quantity for i in same_type)
        ctx["same_type_approx"] = any(
            i.quantity_is_approximate for i in [self.object, *same_type]
        )
        ctx["can_merge"] = (
            not self.object.is_lent and ctx["merge_form"].fields["into"].queryset.exists()
        )
        return ctx


class ItemCreateView(WriteRequiredMixin, CreateView):
    model = Item
    form_class = ItemForm
    template_name = "inventory/item_form.html"

    def borrowed(self):
        """Anything filled in the optional "Borrowed from" section marks the item as not ours."""
        if self.request.method != "POST":
            return False
        fields = ("lender_name", "lender_contact", "due_date", "note")
        return any((self.request.POST.get(f"borrow-{f}") or "").strip() for f in fields)

    def get_borrow_form(self):
        if not hasattr(self, "_borrow_form"):
            data = self.request.POST if self.borrowed() else None
            self._borrow_form = BorrowingForm(data, optional=True)
        return self._borrow_form

    def form_valid(self, form):
        borrow_form = self.get_borrow_form()
        if self.borrowed() and not borrow_form.is_valid():
            return self.form_invalid(form)
        form.instance.created_by = self.request.user
        form.instance.updated_by = self.request.user
        with transaction.atomic():
            response = super().form_valid(form)
            if self.borrowed():
                borrowing = borrow_form.save(commit=False)
                borrowing.item = self.object
                borrowing.recorded_by = self.request.user
                borrowing.save()
        messages.success(
            self.request, "Borrowed item recorded." if self.borrowed() else "Item created."
        )
        return response

    def get_success_url(self):
        return reverse("inventory:item_detail", kwargs={"pk": self.object.pk})

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(_item_form_catalogs())
        ctx["title"] = "Add item"
        ctx["borrow_form"] = self.get_borrow_form()
        ctx["borrowed"] = self.borrowed()
        return ctx


class ItemUpdateView(WriteRequiredMixin, UpdateView):
    model = Item
    form_class = ItemForm
    template_name = "inventory/item_form.html"

    def form_valid(self, form):
        form.instance.updated_by = self.request.user
        messages.success(self.request, "Item saved.")
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("inventory:item_detail", kwargs={"pk": self.object.pk})

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(_item_form_catalogs())
        ctx["title"] = "Edit item"
        return ctx


@write_required
def item_deactivate(request, pk):
    item = get_object_or_404(Item, pk=pk)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    item.is_active = False
    item.updated_by = request.user
    item.save(update_fields=["is_active", "updated_by", "updated_at"])
    messages.info(request, "Item deactivated.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
def item_reactivate(request, pk):
    item = get_object_or_404(Item, pk=pk)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    item.is_active = True
    item.updated_by = request.user
    item.save(update_fields=["is_active", "updated_by", "updated_at"])
    messages.success(request, "Item reactivated.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
def item_delete(request, pk):
    item = get_object_or_404(Item, pk=pk)
    if not user_can_delete(request.user):
        messages.error(request, "You cannot permanently delete items.")
        return redirect("inventory:item_detail", pk=pk)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    try:
        item.delete()
    except ProtectedError:
        messages.error(
            request,
            "Reassign or remove items mounted here before deleting this item.",
        )
        return redirect("inventory:item_detail", pk=pk)
    messages.warning(request, "Item permanently deleted.")
    return redirect("inventory:search")


@write_required
def item_host_lookup(request):
    if request.method != "GET":
        return HttpResponseBadRequest("GET required")
    q = (request.GET.get("q") or "").strip()
    if not q:
        return JsonResponse({"results": []})
    qs = Item.objects.filter(is_active=True).select_related("location", "location__parent")
    if request.GET.get("kind") == "container":
        qs = qs.filter(is_container=True)
    raw_exclude = request.GET.get("exclude") or ""
    if raw_exclude.isdigit():
        skip = [int(raw_exclude)]
        source = Item.objects.filter(pk=skip[0]).first()
        if source:
            skip.extend(source.dependent_pks())
        qs = qs.exclude(pk__in=skip)
    qs = qs.filter(Q(name__icontains=q) | _inventory_number_q(q)).order_by("name")[:20]
    return JsonResponse(
        {
            "results": [
                {
                    "id": item.pk,
                    "label": f"{item.inventory_number} {item.name}",
                    "location": item.location.path_display(),
                }
                for item in qs
            ]
        }
    )


@write_required
def item_install(request, pk):
    item = get_object_or_404(Item, pk=pk)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    form = InstalledInForm(request.POST, item=item)
    if not form.is_valid():
        messages.error(request, "Could not update the host item.")
        return redirect("inventory:item_detail", pk=pk)
    host = form.cleaned_data.get("installed_in")
    item.installed_in = host
    if host:
        # Mounted items are stored together with their host.
        item.stored_in = None
        item.location = host.location
    item.updated_by = request.user
    try:
        item.full_clean()
    except ValidationError as exc:
        err = exc.message_dict.get("installed_in") if getattr(exc, "message_dict", None) else None
        messages.error(request, err[0] if err else "Could not update the host item.")
        return redirect("inventory:item_detail", pk=pk)
    item.save()
    if host:
        messages.success(
            request, f"Mounted on {host.inventory_number} {host.name}."
        )
    else:
        messages.success(request, "No longer mounted on another item.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
def item_store(request, pk):
    item = get_object_or_404(Item, pk=pk)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    form = StoredInForm(request.POST, item=item)
    if not form.is_valid():
        messages.error(request, "Could not update the container.")
        return redirect("inventory:item_detail", pk=pk)
    container = form.cleaned_data.get("stored_in")
    new_name = form.cleaned_data.get("new_container_name")
    with transaction.atomic():
        if not container and new_name:
            container = Item.create_container(new_name, item.location, request.user)
        item.stored_in = container
        if container:
            item.installed_in = None
            item.location = container.location
        item.updated_by = request.user
        try:
            item.full_clean()
        except ValidationError as exc:
            transaction.set_rollback(True)
            errors = getattr(exc, "message_dict", {}).get("stored_in") or exc.messages
            messages.error(request, errors[0] if errors else "Could not update the container.")
            return redirect("inventory:item_detail", pk=pk)
        item.save()
    if container:
        messages.success(
            request, f"Stored in {container.inventory_number} {container.name}."
        )
    else:
        messages.success(request, "No longer stored in a container.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
def item_move_contents(request, pk):
    source = get_object_or_404(Item, pk=pk, is_container=True)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    form = MoveContentsForm(request.POST, item=source)
    if not form.is_valid():
        messages.error(request, "Choose another container.")
        return redirect("inventory:item_detail", pk=pk)
    target = form.cleaned_data["into"]
    with transaction.atomic():
        moved = 0
        for item in source.contents.all():
            item.stored_in = target
            item.updated_by = request.user
            item.save()
            moved += 1
    messages.success(
        request,
        f"Moved {moved} item{'s' if moved != 1 else ''} to {target.inventory_number} "
        f"{target.name}. Deactivate {source.inventory_number} if the container is gone.",
    )
    return redirect("inventory:item_detail", pk=target.pk)


class ContainerListView(ReadRequiredMixin, ListView):
    template_name = "inventory/containers.html"
    context_object_name = "containers"

    def get_queryset(self):
        return active_containers().annotate(
            content_count=Count("contents", filter=Q(contents__is_active=True))
        )


@write_required
def item_split(request, pk):
    item = get_object_or_404(Item, pk=pk, is_active=True)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    if item.is_lent:
        messages.error(request, "Return the loan before splitting off units.")
        return redirect("inventory:item_detail", pk=pk)
    form = SplitItemForm(request.POST, item=item)
    if not form.is_valid():
        errors = [err for errs in form.errors.values() for err in errs]
        messages.error(request, errors[0] if errors else "Could not split off units.")
        return redirect("inventory:item_detail", pk=pk)
    try:
        part = item.split_off(
            form.cleaned_data["quantity"],
            request.user,
            location=form.cleaned_data["location"],
            installed_in=form.cleaned_data.get("installed_in"),
        )
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("inventory:item_detail", pk=pk)
    messages.success(
        request,
        f"Split off {part.quantity} × from {item.inventory_number} as "
        f"{part.inventory_number}. Print a label for the new item.",
    )
    return redirect("inventory:item_detail", pk=part.pk)


@write_required
def item_same_type(request, pk):
    item = get_object_or_404(Item, pk=pk, is_active=True)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    if request.POST.get("remove"):
        item.unlink_same_type()
        messages.info(request, "Removed from the group of same-type items.")
        return redirect("inventory:item_detail", pk=pk)
    form = SameTypeForm(request.POST, item=item)
    if not form.is_valid():
        messages.error(request, "Choose an active item of the same type.")
        return redirect("inventory:item_detail", pk=pk)
    other = form.cleaned_data["same_as"]
    item.link_same_type(other)
    messages.success(request, f"Grouped with {other.inventory_number} {other.name}.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
def item_merge(request, pk):
    item = get_object_or_404(Item, pk=pk, is_active=True)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    form = MergeItemForm(request.POST, item=item)
    if not form.is_valid():
        messages.error(request, "Choose an available item of the same type.")
        return redirect("inventory:item_detail", pk=pk)
    target = form.cleaned_data["into"]
    try:
        item.merge_into(target, request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("inventory:item_detail", pk=pk)
    messages.success(
        request,
        f"Merged {item.inventory_number} into {target.inventory_number}, now "
        f"{target.quantity_display} units. {item.inventory_number} is deactivated.",
    )
    return redirect("inventory:item_detail", pk=target.pk)


@write_required
def loan_create(request, pk):
    item = get_object_or_404(Item, pk=pk, is_active=True)
    if item.is_lent:
        messages.error(request, "Item is already on loan.")
        return redirect("inventory:item_detail", pk=pk)
    if item.is_borrowed:
        messages.error(request, "This item is borrowed from someone else and cannot be lent on.")
        return redirect("inventory:item_detail", pk=pk)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    form = LoanForm(request.POST)
    if form.is_valid():
        loan = form.save(commit=False)
        loan.item = item
        loan.recorded_by = request.user
        loan.save()
        messages.success(request, "Loan recorded.")
    else:
        messages.error(request, "Could not create loan. Check the form.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
def loan_return(request, pk):
    loan = get_object_or_404(Loan, pk=pk, returned_at__isnull=True)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    loan.return_item()
    messages.success(request, "Item returned.")
    return redirect("inventory:item_detail", pk=loan.item_id)


@write_required
@require_POST
def borrowing_create(request, pk):
    """Mark an existing item as borrowed from someone else."""
    item = get_object_or_404(Item, pk=pk, is_active=True)
    if item.is_borrowed:
        messages.error(request, "This item is already marked as borrowed.")
        return redirect("inventory:item_detail", pk=pk)
    if item.is_lent:
        messages.error(request, "The item is lent out; record its return first.")
        return redirect("inventory:item_detail", pk=pk)
    form = BorrowingForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Could not record the borrowing. Check the form.")
        return redirect("inventory:item_detail", pk=pk)
    borrowing = form.save(commit=False)
    borrowing.item = item
    borrowing.recorded_by = request.user
    borrowing.save()
    messages.success(request, "Marked as borrowed.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
@require_POST
def borrowing_give_back(request, pk):
    borrowing = get_object_or_404(
        Borrowing.objects.select_related("item"), pk=pk, returned_at__isnull=True
    )
    try:
        borrowing.give_back(request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("inventory:item_detail", pk=borrowing.item_id)
    messages.success(
        request,
        f"{borrowing.item.inventory_number} given back to its owner; the item is now inactive.",
    )
    return redirect("inventory:item_detail", pk=borrowing.item_id)


@write_required
def still_here(request, pk):
    item = get_object_or_404(Item, pk=pk)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    item.last_seen_at = timezone.now()
    item.missing_since = None
    item.updated_by = request.user
    item.save(update_fields=["last_seen_at", "missing_since", "updated_by", "updated_at"])
    hx = request.headers.get("HX-Request")
    if not hx:
        messages.success(request, "Marked as still here.")
    if hx:
        item.open_loans = list(item.loans.filter(returned_at__isnull=True))
        item.open_borrowings = list(item.borrowings.filter(returned_at__isnull=True))
        return render(request, "inventory/partials/still_here_ok.html", {"item": item})
    return redirect("inventory:item_detail", pk=pk)


@write_required
@require_POST
def item_mark_missing(request, pk):
    item = get_object_or_404(Item, pk=pk, is_active=True)
    if not item.is_missing:
        item.missing_since = timezone.now()
        item.updated_by = request.user
        item.save(update_fields=["missing_since", "updated_by", "updated_at"])
    messages.warning(request, "Marked as missing. Use “Found it” once it turns up again.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
@require_POST
def item_mark_found(request, pk):
    item = get_object_or_404(Item, pk=pk)
    if item.is_missing:
        item.missing_since = None
        item.last_seen_at = timezone.now()
        item.updated_by = request.user
        item.save(update_fields=["missing_since", "last_seen_at", "updated_by", "updated_at"])
        messages.success(request, "No longer missing.")
    return redirect("inventory:item_detail", pk=pk)


MAX_QUANTITY = 1_000_000


@write_required
@require_POST
def item_quantity(request, pk):
    """Quick quantity change from the item page: -1, +1, or a typed number."""
    item = get_object_or_404(Item, pk=pk, is_active=True)
    raw = (request.POST.get("quantity") or "").strip()
    quantity = int(raw) if raw.isdigit() else item.quantity
    op = request.POST.get("op")
    if op == "minus":
        quantity -= 1
    elif op == "plus":
        quantity += 1
    quantity = min(max(quantity, 1), MAX_QUANTITY)
    if quantity != item.quantity:
        item.quantity = quantity
        item.updated_by = request.user
        item.save(update_fields=["quantity", "updated_by", "updated_at"])
        if not request.headers.get("HX-Request"):
            messages.success(request, f"Quantity set to {item.quantity_display}.")
    return redirect("inventory:item_detail", pk=pk)


@write_required
def item_photo(request, pk):
    item = get_object_or_404(Item, pk=pk)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    uploaded = request.FILES.get("photo")
    if not uploaded:
        messages.error(request, "Take or choose a photo first.")
        return redirect("inventory:item_detail", pk=pk)
    try:
        processed = process_item_photo(uploaded)
    except ValidationError as exc:
        message = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
        messages.error(request, message)
        return redirect("inventory:item_detail", pk=pk)
    item.photo = processed
    item.updated_by = request.user
    # The replaced file and its thumbnails are removed by inventory.signals.
    item.save(update_fields=["photo", "updated_by", "updated_at"])
    if processed.was_reduced:
        messages.warning(
            request,
            "Photo saved, but it was larger than 5 MB and had to be reduced. "
            "Check it and replace it if the quality is not good enough.",
        )
    else:
        messages.success(request, "Photo saved.")
    return redirect("inventory:item_detail", pk=pk)


class CurrentLoansView(ReadRequiredMixin, ListView):
    model = Loan
    template_name = "inventory/current_loans.html"
    context_object_name = "loans"
    paginate_by = 50

    def get_queryset(self):
        return (
            Loan.objects.filter(returned_at__isnull=True)
            .select_related("item", "item__location", "recorded_by")
            .order_by("due_date")
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["borrowings"] = (
            Borrowing.objects.filter(returned_at__isnull=True)
            .select_related("item", "item__location", "recorded_by")
            .order_by(F("due_date").asc(nulls_last=True), "borrowed_at")
        )
        return ctx


class LoanHistoryView(ReadRequiredMixin, ListView):
    model = Loan
    template_name = "inventory/loan_history.html"
    context_object_name = "loans"
    paginate_by = 50

    def get_queryset(self):
        qs = Loan.objects.select_related("item", "recorded_by").order_by("-borrowed_at")
        q = self.request.GET.get("q", "").strip()
        if q:
            filters = Q(item__name__icontains=q)
            if user_can_see_loan_pii(self.request.user):
                filters |= Q(borrower_name__icontains=q) | Q(borrower_contact__icontains=q)
            qs = qs.filter(filters)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["q"] = self.request.GET.get("q", "")
        return ctx


class NotSeenRecentlyView(ReadRequiredMixin, ListView):
    model = Item
    template_name = "inventory/not_seen.html"
    context_object_name = "items"
    paginate_by = 50

    def get_queryset(self):
        return (
            Item.objects.filter(is_active=True)
            .select_related("location", "location__parent", "project", "installed_in")
            .order_by(OrderBy(F("last_seen_at"), descending=False, nulls_first=True))
        )


class LocationListView(ReadRequiredMixin, ListView):
    model = Location
    template_name = "inventory/locations.html"
    context_object_name = "rooms"

    def get_queryset(self):
        places = Location.objects.annotate(item_count=Count("items")).order_by(Lower("name"))
        return (
            Location.objects.filter(parent__isnull=True)
            .prefetch_related(Prefetch("children", queryset=places))
            .order_by(Lower("name"))
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["room_form"] = RoomForm()
        ctx["place_form"] = PlaceForm()
        return ctx


@write_required
def location_add_room(request):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    form = RoomForm(request.POST)
    if form.is_valid():
        room, created = Location.get_or_create_room(form.cleaned_data["name"])
        if created:
            messages.success(request, f"Room {room.name} added.")
        else:
            messages.info(request, f"Room {room.name} already exists.")
    else:
        messages.error(request, "Could not add room.")
    return redirect("inventory:locations")


@write_required
def location_add_place(request):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    form = PlaceForm(request.POST)
    if form.is_valid():
        place, created = Location.get_or_create_place(
            form.cleaned_data["room"], form.cleaned_data["name"]
        )
        if created:
            messages.success(
                request, f"Place {place.path_display()} added."
            )
        else:
            messages.info(request, f"Place {place.path_display()} already exists.")
    else:
        messages.error(request, "Could not add place. Choose a room and a name.")
    return redirect("inventory:locations")


@write_required
def location_rename_room(request, pk):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    room = get_object_or_404(Location, pk=pk, parent__isnull=True)
    form = RoomForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Could not rename room.")
        return redirect("inventory:locations")
    name = form.cleaned_data["name"]
    clash = (
        Location.objects.filter(parent__isnull=True, name__iexact=name)
        .exclude(pk=room.pk)
        .exists()
    )
    if clash:
        messages.error(request, f"Room {name} already exists.")
        return redirect("inventory:locations")
    if room.name != name:
        room.name = name
        room.save(update_fields=["name"])
        messages.success(request, f"Room renamed to {room.name}.")
    return redirect("inventory:locations")


@write_required
def location_delete_place(request, pk):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    place = get_object_or_404(Location, pk=pk, parent__isnull=False)
    room = place.parent
    name = place.name
    with transaction.atomic():
        moved = Item.objects.filter(location=place).update(
            location=room,
            updated_at=timezone.now(),
            updated_by=request.user,
        )
        place.delete()
    if moved:
        messages.success(
            request,
            f"Place {name} removed. {moved} item(s) now in {room.name}.",
        )
    else:
        messages.success(request, f"Place {name} removed.")
    return redirect("inventory:locations")


class LocationDetailView(ReadRequiredMixin, DetailView):
    model = Location
    template_name = "inventory/location_detail.html"
    context_object_name = "location"

    def get_queryset(self):
        return Location.objects.select_related("parent")

    def get(self, request, *args, **kwargs):
        if (
            getattr(request.resolver_match, "url_name", "") == "location_short"
            and user_can_write(request.user)
        ):
            stocktake = get_open_stocktake(request)
            if stocktake:
                self.object = self.get_object()
                stocktake.current_location = self.object
                stocktake.current_container = None
                stocktake.save(update_fields=["current_location", "current_container"])
                set_active_stocktake(request, stocktake)
                messages.success(
                    request, f"Now counting {self.object.path_display()}."
                )
                return redirect("inventory:stocktake_detail", pk=stocktake.pk)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ids = self.object.get_descendant_ids()
        ctx["items"] = (
            Item.objects.filter(is_active=True, location_id__in=ids)
            .select_related("location", "location__parent", "project", "installed_in", "stored_in")
            .order_by("name")
        )
        ctx["children"] = self.object.children.order_by(Lower("name"))
        return ctx
