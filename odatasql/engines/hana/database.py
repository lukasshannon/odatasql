"""Load and independently compare trusted SAP HANA snapshots."""

import importlib
import json
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from odatasql.provenance.behavior import replay

from ..native.artifacts import FILES, digest, write_verification
from ..native.comparison import compare
from .profile import HanaProfile, quote
from .values import MASK, canonical


def settings(uri: str) -> dict:
    """Allow unencrypted connections only for explicitly local instances."""
    try:
        parts = urlsplit(uri)
        tls = parts.scheme == "hana+tls"
        if (
            not (
                tls
                or (parts.scheme == "hana" and parts.hostname in ("localhost", "127.0.0.1", "::1"))
            )
            or not parts.hostname
            or not parts.port
            or not parts.username
            or not parts.password
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise ValueError
        return dict(
            address=parts.hostname,
            port=parts.port,
            user=unquote(parts.username),
            password=unquote(parts.password),
            encrypt=tls,
            sslValidateCertificate=True,
            autocommit=False,
        )
    except ValueError:
        raise ValueError("Use hana+tls://user:password@host:port or hana:// on loopback.") from None


def structure(cur: Any, plan: dict) -> list[str]:
    """Check ordered key membership, types, identities and enforced foreign keys."""
    schema = plan["schema"]
    cur.execute(
        "SELECT TABLE_NAME,IS_COLUMN_TABLE FROM SYS.TABLES WHERE SCHEMA_NAME=?",
        (schema,),
    )
    if dict(cur.fetchall()) != {name: "TRUE" for name in plan["tables"]}:
        return ["Column table inventory differs."]
    issues = []
    for name, table in plan["tables"].items():
        args = (schema, name)
        cur.execute(
            """SELECT COLUMN_NAME,DATA_TYPE_NAME,LENGTH,SCALE,IS_NULLABLE,GENERATION_TYPE
                       FROM SYS.TABLE_COLUMNS WHERE SCHEMA_NAME=? AND TABLE_NAME=?""",
            args,
        )
        observed = {}
        for key, kind, size, scale, nullable, generated in cur.fetchall():
            if kind == "DECIMAL":
                kind = f"DECIMAL({size},{scale})"
            elif kind in ("NVARCHAR", "VARBINARY"):
                kind = f"{kind}({size})"
            observed[key] = (kind, nullable == "TRUE", generated or "")
        expected = {}
        for key, col in table["columns"].items():
            expected[key] = (
                col["type"],
                col["nullable"],
                "BY DEFAULT AS IDENTITY" if col["identity"] else "",
            )
            if "offset_column" in col:
                expected[col["offset_column"]] = ("NVARCHAR(6)", col["nullable"], "")
        if observed != expected:
            issues.append(f"{name}: column types, nullability or generation differ.")
        cur.execute(
            """SELECT CONSTRAINT_NAME,COLUMN_NAME,IS_PRIMARY_KEY FROM SYS.CONSTRAINTS
        WHERE SCHEMA_NAME=? AND TABLE_NAME=? AND (IS_PRIMARY_KEY='TRUE' OR IS_UNIQUE_KEY='TRUE')
        ORDER BY CONSTRAINT_NAME,POSITION""",
            args,
        )
        keys: dict[str, list] = defaultdict(list)
        for label, key, primary in cur.fetchall():
            keys[label].append((key, primary == "TRUE"))
        required = [[(k, False) for k in key] for key in table["unique"]]
        if table["key"]:
            required.append([(k, True) for k in table["key"]])
        if sorted(keys.values()) != sorted(required):
            issues.append(f"{name}: primary or unique keys differ.")
        cur.execute(
            """SELECT CONSTRAINT_NAME,COLUMN_NAME,REFERENCED_SCHEMA_NAME,REFERENCED_TABLE_NAME,
        REFERENCED_COLUMN_NAME,DELETE_RULE,IS_ENFORCED,IS_VALIDATED FROM SYS.REFERENTIAL_CONSTRAINTS
        WHERE SCHEMA_NAME=? AND TABLE_NAME=? ORDER BY CONSTRAINT_NAME,POSITION""",
            args,
        )
        relations: dict[str, list] = defaultdict(list)
        for label, *items in cur.fetchall():
            relations[label].append(tuple(items))
        links = [
            [
                (k, schema, fk["target"], ref, fk.get("on_delete", "RESTRICT"), "TRUE", "TRUE")
                for k, ref in zip(fk["columns"], fk["references"], strict=True)
            ]
            for fk in table["foreign_keys"]
        ]
        if sorted(relations.values()) != sorted(links):
            issues.append(f"{name}: foreign keys, actions or validation differ.")
    return issues


def decode(value: Any) -> str | None:
    """Read LOBs, exact decimals and binary cells without routing through floats."""
    if value is None:
        return None
    if hasattr(value, "read"):
        value = value.read()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return value.hex()
    return str(value)


def verify(cur: Any, profile: HanaProfile, plan: dict, directory: Path) -> dict:
    """Compare catalog, every snapshot cell and any recorded behavior probes."""
    issues = structure(cur, plan)
    result: dict = {
        "structure": issues,
        "passed": not issues,
        "tables": {},
        "unverified": [
            "Source isolation",
            "Sequence settings, defaults and check expressions",
            "Behavior beyond tested literals",
        ],
    }
    if issues:
        return result
    if evidence := plan["provenance"].get("behavior"):
        result["behavior"] = replay(cur, evidence, hana=True)

    def read_rows(name: str, columns: dict) -> Iterator[dict]:
        fields = []
        for key, col in columns.items():
            field = quote(key)
            if col["type"] == "TIMESTAMP":
                field = f"TO_NVARCHAR({field},'{MASK}')"
            fields.append(field)
            if "offset_column" in col:
                fields.append(quote(col["offset_column"]))
        cur.execute(f"SELECT {', '.join(fields)} FROM {profile.table(name)}")
        while (row := cur.fetchone()) is not None:
            values = {}
            cells = iter(row)
            for key, col in columns.items():
                value = decode(next(cells))
                if col["type"] == "TIMESTAMP" and value is not None:
                    value = value.replace(" ", "T")
                if "offset_column" in col:
                    suffix = next(cells)
                    if (value is None) != (suffix is None):
                        raise ValueError("Incomplete timestamp offset pair.")
                    if value is not None:
                        value += suffix
                values[key] = value
            yield values

    return compare(plan, directory, result, read_rows, canonical)


def database(directory: Path, connection: str, *, load: bool = False) -> dict:
    """Create only an absent schema and commit only a verified snapshot."""
    plan = json.loads((directory / "mapping.json").read_bytes())
    profile = HanaProfile(plan["schema"])
    if plan["dialect"] != "hana":
        raise ValueError("Expected a HANA recipe.")
    for file in FILES:
        if digest(directory / file) != plan["sha256"][file]:
            raise ValueError(f"{file} differs from the generated recipe.")
    config = settings(connection)
    try:
        client = importlib.import_module("hdbcli.dbapi")
    except ImportError:
        raise ValueError("Install odatasql[hana] to load or verify SAP HANA snapshots.") from None
    phase = "connection"
    try:
        with closing(client.connect(**config)) as db, closing(db.cursor()) as cur:
            db.setautocommit(False)
            try:
                phase = "schema check"
                if load:
                    cur.execute("SET TRANSACTION AUTOCOMMIT DDL OFF")
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cur.execute(
                    "SELECT SCHEMA_NAME FROM SYS.SCHEMAS WHERE SCHEMA_NAME=?", (profile.schema,)
                )
                exists = cur.fetchone() is not None
                creating = load and not exists
                if not creating and not exists:
                    raise ValueError("Missing HANA schema.")
                if creating:
                    for file in ("schema.sql", "data.sql", "constraints.sql"):
                        phase = file
                        with (directory / file).open(encoding="utf8") as commands:
                            for line in commands:
                                cur.execute(line.rstrip().removesuffix(";"))
                phase = "verification"
                result = verify(cur, profile, plan, directory)
                if creating and result["passed"]:
                    phase = "commit"
                    db.commit()
                else:
                    db.rollback()
            except BaseException:
                db.rollback()
                raise
    except Exception:
        raise ValueError(
            f"SAP HANA {phase} failed. Check connection, privileges and types."
        ) from None
    result["operation"] = "load" if creating else "verify"
    return write_verification(directory, result)
