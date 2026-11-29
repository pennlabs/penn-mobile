import json

from rest_framework import serializers

from dining.models import DiningItem, DiningMenu, DiningStation, Venue
from dining.search import DIETARY_FILTER_FIELDS


class VenueSerializer(serializers.ModelSerializer):
    class Meta:
        model = Venue
        fields = "__all__"


class DiningItemSerializer(serializers.ModelSerializer):
    nutrition_info = serializers.SerializerMethodField()

    class Meta:
        model = DiningItem
        exclude = ("embedding",)

    def get_nutrition_info(self, obj):
        try:
            return json.loads(obj.nutrition_info)
        except json.JSONDecodeError:
            return obj.nutrition_info


class DiningStationSerializer(serializers.ModelSerializer):
    items = DiningItemSerializer(many=True)

    class Meta:
        model = DiningStation
        fields = ("name", "items")


class DiningMenuSerializer(serializers.ModelSerializer):
    venue = VenueSerializer()
    stations = DiningStationSerializer(many=True)

    class Meta:
        model = DiningMenu
        fields = "__all__"


class DiningSearchSerializer(serializers.Serializer):
    q = serializers.CharField(required=False, allow_blank=True, max_length=255)
    date = serializers.DateField(required=False, input_formats=["%Y-%m-%d"])
    serving_time = serializers.DateTimeField(required=False, input_formats=["iso-8601"])

    def get_fields(self):
        fields = super().get_fields()
        fields.update(
            {name: serializers.BooleanField(required=False) for name in DIETARY_FILTER_FIELDS}
        )
        return fields

    def validate(self, attrs):
        if "date" in attrs and "serving_time" in attrs:
            raise serializers.ValidationError(
                {"serving_time": ["Use either date or serving_time, not both."]}
            )
        return attrs
