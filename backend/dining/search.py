"""Dining search orchestration, independent of HTTP and the legacy menu caches."""

from django.db.models import Case, IntegerField, Prefetch, Value, When
from django.db.models.functions import Lower
from django.utils import timezone

from dining.models import DiningItem, DiningMenu, DiningStation
from dining.utils.menus import latest_menus


# Explicit public API allowlist; never accept arbitrary ORM lookup parameters.
DIETARY_FILTER_FIELDS = (
    "vegetarian",
    "vegan",
    "in_balance",
    "halal",
    "kosher",
    "jain",
    "farm_to_fork",
    "locally_crafted",
    "garden_grown",
    "seafood_watch",
    "organic",
    "humane",
    "raw_undercooked",
    "peanut",
    "tree_nut",
    "sesame",
    "shellfish",
    "fish",
    "soy",
    "milk",
    "egg",
    "ask_us",
    "wheat_gluten",
)


def search_items(queryset, query):
    """Replace this matcher for future typo/semantic search; preserve dietary filters.

    Return a DiningItem queryset with deterministic relevance ordering. The input
    already enforces every selected tag, so later rankers must keep that scope.
    """
    if not query:
        return queryset.order_by(Lower("name"), "item_id")
    return (
        queryset.filter(name__icontains=query)
        .annotate(
            search_rank=Case(
                When(name__iexact=query, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("search_rank", Lower("name"), "item_id")
    )


def search_menus(parameters, *, now=None):
    """Build nested matches using validated parameters and at most three queries."""
    now = now if now is not None else timezone.now()
    menus = DiningMenu.objects.all()
    date = parameters.get("date")
    if date is not None:
        menus = menus.filter(date=date)
        if date == timezone.localdate(now):
            menus = menus.filter(start_time__lte=now, end_time__gt=now)
    else:
        serving_time = parameters.get("serving_time", now)
        menus = menus.filter(start_time__lte=serving_time, end_time__gt=serving_time)

    filters = {field: parameters[field] for field in DIETARY_FILTER_FIELDS if field in parameters}
    items = search_items(DiningItem.objects.filter(**filters), parameters.get("q", ""))
    stations = (
        DiningStation.objects.filter(items__in=items.order_by())
        .distinct()
        .order_by("id")
        .prefetch_related(Prefetch("items", queryset=items))
    )
    menus = (
        latest_menus(menus)
        .select_related("venue")
        .order_by("date", "start_time", "venue_id", "id")
        .prefetch_related(Prefetch("stations", queryset=stations))
    )
    # This uses prefetched stations. Selecting latest menus BEFORE pruning keeps
    # an older matching menu from resurfacing when its replacement has no matches.
    return [menu for menu in menus if menu.stations.all()]
