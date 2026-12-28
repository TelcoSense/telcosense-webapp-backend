"""Read-only checks for model columns and aggregate data quality indicators."""

from sqlalchemy import func, select

from backend import create_app, db
from backend.db_models import AuthBlocklist, Calculation, User
from backend.db_models_cml import Link
from backend.db_models_ws import WeatherStation


def check_schema():
    for key, metadata in db.metadatas.items():
        with db.engines[key].connect() as conn:
            for table in metadata.sorted_tables:
                conn.execute(select(table).limit(0))
                print(f"{key or 'app'}: {table.name} columns readable")


def indicators():
    def repeated(*columns):
        return select(*columns).group_by(*columns).having(func.count() > 1)

    checks = {
        "Accounts with disabled link access and a stored tier": select(User.id).where(
            User.link_access.is_(False), User.link_access_type.is_not(None)
        ),
        "Duplicate calculation names per owner": repeated(
            Calculation.user_id, Calculation.name
        ),
        "Invalid calculation windows": select(Calculation.id).where(
            Calculation.end <= Calculation.start
        ),
        "Duplicate revoked sessions": repeated(AuthBlocklist.session_id).where(
            AuthBlocklist.session_id.is_not(None)
        ),
        "Ambiguous revocation targets": select(AuthBlocklist.id).where(
            AuthBlocklist.jti.is_(None) == AuthBlocklist.session_id.is_(None)
        ),
        "Duplicate weather station WSI values": repeated(WeatherStation.wsi),
        "Duplicate weather station GH IDs": repeated(WeatherStation.gh_id),
        "Links with missing endpoints": select(Link.id).where(
            Link.ip_address_A.is_(None) | Link.ip_address_B.is_(None)
        ),
    }
    for label, query in checks.items():
        # Keep the originating ORM mapper so Flask selects the right database.
        model = query.column_descriptions[0]["entity"]
        count = db.session.scalar(
            select(func.count()).select_from(query.subquery()),
            bind_arguments={"mapper": model},
        )
        yield label, count


if __name__ == "__main__":
    with create_app().app_context():
        check_schema()
        for label, count in indicators():
            print(f"{label}: {count}")
