"""Create an empty application database only when it does not exist."""

from sqlalchemy import create_engine

from backend.app_config import database_url, read_config


def main():
    url = database_url(read_config())
    engine = create_engine(url._replace(database=None))
    name = engine.dialect.identifier_preparer.quote_identifier(url.database)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE DATABASE IF NOT EXISTS {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )


if __name__ == "__main__":
    main()
