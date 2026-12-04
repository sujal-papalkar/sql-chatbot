"""Reference columns bind to lookups by name structure; the names here are made up on purpose."""
import pytest

from app.catalog.builder import resolve_lookup_table

TABLES = {
    "colour_master", "colour_type_master", "shade_master",
    "garden_shade_master", "field_shade_master",
    "person_job_master", "tool_master", "garden_tool_master",
    "spot_master", "visit_master",
}


@pytest.mark.parametrize("src, column, expected", [
    ("orders", "colour_id", "colour_master"),               # plain name
    ("plot_garden", "shade_ids", "garden_shade_master"),    # qualified by the source table
    ("plot_lake", "shade_ids", "shade_master"),             # no qualifier fits: plain name
    ("person_master", "job_id", "person_job_master"),       # owner-qualified lookup
    ("plot_garden", "other_tool_ids", "garden_tool_master"),  # modifier word ignored
    ("orders", "size_id", None),                            # no lookup exists
    ("orders", "spot", None),                               # not a reference column
])
def test_resolution(src, column, expected):
    assert resolve_lookup_table(src, column, TABLES) == expected


def test_type_variant_used_when_plain_missing():
    assert resolve_lookup_table("orders", "hue_id", {"hue_type_master"}) == "hue_type_master"


def test_two_equally_good_lookups_stay_unresolved():
    assert resolve_lookup_table("a_garden_field", "shade_id", {"garden_shade_master", "field_shade_master"}) is None
