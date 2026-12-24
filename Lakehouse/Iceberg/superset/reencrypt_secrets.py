"""Keep Superset's stored secrets readable when SUPERSET_SECRET_KEY changes.

Superset encrypts the secrets of saved database connections (passwords, extra settings,
certificates, SSH tunnels, login tokens) with its secret key. With another key it cannot
read them, and it does not even start: `superset init` stops with "Invalid decryption
key". The service superset-init therefore runs this script first. A stored secret that the
current key does not fit is decrypted with a former key and stored again with the current
one. The former keys are SUPERSET_PREVIOUS_SECRET_KEY, if it is set, and the development
key that is in use while .env names none.

All changes are made in one transaction: a run that is interrupted, or that finds a secret
which no key fits, leaves the database as it was.

Superset has a command for this, `superset re-encrypt-secrets`, but in 6.1.0 it looks for
the encrypted columns in `db.metadata`, which holds no tables. It finds none, changes
nothing and reports success.
"""

import os
import sys

# The key that docker-compose.yml and superset_config.py use while none is set.
DEVELOPMENT_KEY = "this_is_a_very_secret_key"

# The tokens of users who have logged in to a database. Superset reads one only when its
# user runs a query, so it starts all the same when it cannot read them.
LOGIN_TOKENS = "database_user_oauth2_tokens"


def decrypt(column_type, keys, value):
    """The first of `keys` that `value` was encrypted with, and the text: (key, text) or None.

    Nothing in a stored value tells whether a key is the right one, and a wrong key turns
    about one short value in 8,000 into readable text by chance. So the text must first
    give the same bytes when it is encrypted again. Text that is merely readable counts
    only after that: a secret that ends in `*`, the padding character, loses it on reading.
    """
    for same_bytes in (True, False):
        for key in keys:
            cipher = column_type.copy()
            cipher.key = key
            try:
                text = cipher.process_result_value(value, None)
            except ValueError:
                continue
            if not same_bytes or cipher.process_bind_param(text, None) == value:
                return key, text
    return None


def encrypted_columns(metadata):
    """{table name: {column name: type}} for every encrypted column of Superset's models."""
    from sqlalchemy_utils import StringEncryptedType

    found = {}
    for table in metadata.tables.values():
        columns = {c.name: c.type for c in table.columns if isinstance(c.type, StringEncryptedType)}
        if columns:
            found[table.name] = columns
    return found


def reencrypt(engine, encrypted, current, former):
    """Store every secret that only a `former` key fits with the `current` one; how many."""
    import sqlalchemy as sa

    database = sa.inspect(engine)
    changed, unreadable = 0, []
    with engine.begin() as connection:
        for name, types in encrypted.items():
            # A new database has no tables yet, and one of an older release lacks columns
            # until `superset db upgrade` has run.
            if not database.has_table(name):
                continue
            stored = {c["name"] for c in database.get_columns(name)}
            types = {column: kind for column, kind in types.items() if column in stored}
            # Plain columns instead of Superset's models: they give the bytes as stored, and
            # an update does not touch "changed on" and "changed by".
            table = sa.table(name, sa.column("id"), *(sa.column(c, sa.LargeBinary) for c in types))
            for row in connection.execute(sa.select(table)).mappings().all():
                update = {}
                for column, kind in types.items():
                    if row[column] is None:
                        continue
                    found = decrypt(kind, [current, *former], row[column])
                    if found is None:
                        unreadable.append((name, f"{name}.{column} (id {row['id']})"))
                    elif found[0] != current:
                        cipher = kind.copy()
                        cipher.key = current
                        update[column] = cipher.process_bind_param(found[1], None)
                if update:
                    connection.execute(sa.update(table).where(table.c.id == row["id"]).values(update))
                    changed += len(update)

        needed = [what for name, what in unreadable if name != LOGIN_TOKENS]
        if needed:
            raise SystemExit(
                "reencrypt_secrets: Superset cannot start, because no known key fits these stored secrets:\n"
                f"    {', '.join(needed)}\n"
                "  They were encrypted with a former SUPERSET_SECRET_KEY. Set SUPERSET_PREVIOUS_SECRET_KEY in\n"
                "  .env to that key (see .env.example) and start again. Nothing was changed."
            )
    if unreadable:
        print(
            "reencrypt_secrets: WARNING: no known key fits these login tokens:\n"
            f"    {', '.join(what for _, what in unreadable)}\n"
            "  Queries of their users fail until SUPERSET_PREVIOUS_SECRET_KEY names the former key, or until\n"
            "  these rows are deleted. After that the users can log in to the database again.",
            file=sys.stderr,
        )
    return changed


def main():
    from superset.app import create_app

    app = create_app()
    with app.app_context():
        from flask_appbuilder import Model
        from superset import db

        encrypted = encrypted_columns(Model.metadata)
        if not encrypted:
            print(
                "reencrypt_secrets: WARNING: found no encrypted columns in the tables of this Superset release,\n"
                "  so the stored secrets were not checked against SUPERSET_SECRET_KEY.",
                file=sys.stderr,
            )
        former = [key for key in (os.environ.get("SUPERSET_PREVIOUS_SECRET_KEY"), DEVELOPMENT_KEY) if key]
        changed = reencrypt(db.engine, encrypted, app.config["SECRET_KEY"], former)
        if changed:
            print(f"reencrypt_secrets: encrypted {changed} stored secrets again with the current SUPERSET_SECRET_KEY.")


if __name__ == "__main__":
    main()
