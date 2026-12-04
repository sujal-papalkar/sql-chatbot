"""A staff name given without its stored title binds to the one stored value."""
import pytest

from app.catalog.models import CatalogColumn, CatalogTable
from app.sql.guard import SQLGuardError, validate_and_rewrite_sql

NAMES = ["Dr. Ana Rao", "Dr. Bo Lee", "Super Admin"]
CATALOG = {
    "staff_view": CatalogTable(
        table_name="staff_view", schema_name="public", kind="table",
        columns=[
            CatalogColumn(table_name="staff_view", column_name="person_id", data_type="INTEGER"),
            CatalogColumn(table_name="staff_view", column_name="staff_name", data_type="TEXT", allowed_values=NAMES),
        ],
    ),
}


def _guard(sql):
    return validate_and_rewrite_sql(sql, role="doctor", catalog_tables=CATALOG, one_to_many_tables=set(), security_tables=set())


@pytest.mark.parametrize("given", ["Ana Rao", "ana rao", "Doctor Ana Rao", "Dr Ana Rao"])
def test_name_without_title_binds_to_stored_value(given):
    out = _guard(f"SELECT s.person_id FROM staff_view s WHERE s.staff_name = '{given}'")
    assert "'Dr. Ana Rao'" in out


def test_unknown_name_is_still_rejected():
    with pytest.raises(SQLGuardError):
        _guard("SELECT s.person_id FROM staff_view s WHERE s.staff_name = 'Ana Roy'")
