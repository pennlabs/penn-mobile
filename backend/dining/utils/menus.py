from django.db.models import F, Window
from django.db.models.functions.window import RowNumber


def latest_menus(queryset):
    """Select the newest loaded copy of each venue's meal before matching items."""
    return queryset.annotate(
        rn=Window(
            expression=RowNumber(),
            partition_by=[
                F("venue_id"),
                F("date"),
                F("service"),
                F("start_time"),
                F("end_time"),
            ],
            order_by=[F("id").desc()],
        )
    ).filter(rn=1)
