"""Load a trusted Oracle snapshot and verify the owner catalog and all cells."""

from __future__ import annotations

import importlib
import json
import re
import time
from collections import defaultdict
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from odatasql import edm
from odatasql.provenance.behavior import replay

from ..native.artifacts import FILES, digest, write_verification
from ..native.comparison import compare
from .profile import OracleProfile, identity_statements, quote
from .values import TIME_FORMAT


def driver() -> Any:
    """Load the optional Python driver only when a live connection is requested."""
    try:
        return importlib.import_module("oracledb")
    except ImportError:
        raise ValueError("Install odatasql[oracle] to load or verify Oracle snapshots.") from None


def settings(uri: str) -> dict:
    """Accept a dedicated service URI and require verified TLS outside loopback."""
    try:
        parts = urlsplit(uri)
        if (
            parts.scheme not in ("oracle", "oracle+tcps")
            or not parts.hostname
            or not parts.username
            or not parts.password
            or parts.query
            or parts.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_.-]+", parts.path)
        ):
            raise ValueError
        secure = parts.scheme == "oracle+tcps"
        if not secure and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError
        return dict(
            user=unquote(parts.username),
            password=unquote(parts.password),
            host=parts.hostname,
            port=parts.port or (2484 if secure else 1521),
            service_name=parts.path[1:],
            protocol="tcps" if secure else "tcp",
            ssl_server_dn_match=True,
            tcp_connect_timeout=15,
        )
    except ValueError:
        raise ValueError(
            "Use oracle+tcps://user:password@host:port/service or oracle:// on loopback."
        ) from None


def structure(cur: Any, plan: dict) -> list[str]:
    """Compare types, widths, identities and ordered validated key relationships."""
    issues = []
    tables = plan["tables"]
    existing = {r[0] for r in cur.execute("SELECT table_name FROM user_tables")}
    if existing != set(tables):
        return ["Table inventory differs."]
    for name, table in tables.items():
        actual = {}
        for key, kind, p, s, width, units, nullable, identity in cur.execute(
            """
            SELECT column_name,data_type,data_precision,data_scale,CASE WHEN data_type='RAW' THEN data_length ELSE char_length END,char_used,nullable,identity_column
            FROM user_tab_columns WHERE table_name=:t""",
            t=name,
        ):
            if kind == "NUMBER":
                kind = f"NUMBER({p},{s})"
            elif kind == "VARCHAR2":
                kind = f"VARCHAR2({width} {'CHAR' if units=='C' else 'BYTE'})"
            elif kind == "RAW":
                kind = f"RAW({width})"
            actual[key] = (kind, nullable == "Y", identity == "YES")
        expected = {
            k: (c["type"], c["nullable"], c["identity"]) for k, c in table["columns"].items()
        }
        if actual != expected:
            issues.append(f"{name}: column type, nullability or identity differs.")
        keys: dict[str, list] = defaultdict(list)
        for (
            constraint,
            kind,
            local,
            owner,
            parent,
            remote,
            action,
            status,
            valid,
            defer,
        ) in cur.execute(
            """
            SELECT k.constraint_name,k.constraint_type,c.column_name,k.r_owner,r.table_name,p.column_name,
                   k.delete_rule,k.status,k.validated,k.deferrable
            FROM user_constraints k JOIN user_cons_columns c ON c.constraint_name=k.constraint_name
            LEFT JOIN user_constraints r ON r.constraint_name=k.r_constraint_name
            LEFT JOIN user_cons_columns p ON p.constraint_name=r.constraint_name AND p.position=c.position
            WHERE k.table_name=:t AND k.constraint_type IN ('P','U','R')
            ORDER BY k.constraint_name,c.position""",
            t=name,
        ):
            if (
                status != "ENABLED"
                or valid != "VALIDATED"
                or (kind == "R" and (defer != "DEFERRABLE" or owner != plan["schema"]))
            ):
                issues.append(f"{name}: inactive or unexpected constraint.")
            keys[constraint].append((kind, local, parent, remote, action))
        links = []
        if table["key"]:
            links.append([("P", k, None, None, None) for k in table["key"]])
        links.extend([("U", k, None, None, None) for k in cols] for cols in table["unique"])
        for fk in table["foreign_keys"]:
            action = fk.get("on_delete", "NO ACTION").replace("RESTRICT", "NO ACTION")
            links.append(
                [
                    ("R", k, fk["target"], ref, action)
                    for k, ref in zip(fk["columns"], fk["references"], strict=True)
                ]
            )
        if sorted(links, key=repr) != sorted(keys.values(), key=repr):
            issues.append(f"{name}: primary, unique or foreign keys differ.")
    return issues


def projection(name: str, col: dict) -> str:
    """Use Oracle formatting to bypass driver rounding and datetime truncation."""
    ref = quote(name)
    kind = col["type"]
    if kind.startswith("NUMBER"):
        return f"TO_CHAR({ref},'TM9')"
    if kind == "DATE":
        return f"TO_CHAR({ref},'YYYY-MM-DD') || CASE WHEN {ref} <> TRUNC({ref}) THEN TO_CHAR({ref},'HH24:MI:SS') END"
    if kind.startswith("TIMESTAMP"):
        fmt = TIME_FORMAT + ("TZH:TZM" if kind.endswith("WITH TIME ZONE") else "")
        return f"TO_CHAR({ref},'{fmt}')"
    return ref


def decode(value: Any, col: dict) -> str | None:
    """Reverse LOB transport and escaped empty scalar representations."""
    if value is None:
        return None
    if hasattr(value, "read"):
        value = value.read()
    if isinstance(value, bytes):
        if col["type"].startswith("RAW") and value.startswith(b"\0"):
            value = value[1:]
        return value.hex()
    if col["type"].startswith("VARCHAR2") and value.startswith("\x01"):
        value = value[1:]
    return str(value)


def canonical(value: str | None, col: dict) -> str | None:
    """Treat equivalent decimal spellings alike while comparing offsets independently."""
    if value is None:
        return None
    kind = col["type"]
    if kind.startswith("NUMBER"):
        return edm.Decimal.to_sql_key(Decimal(value))
    if kind.startswith("BINARY_"):
        return str(edm.PRIMITIVES[col["primitive"]].to_sql(value))
    if kind.endswith("WITH TIME ZONE"):
        zone = value[-1:] if value.upper().endswith("Z") else value[-6:]
        return edm.DateTime.to_sql_key(value[: -len(zone)]) + (
            "+00:00" if zone.upper() == "Z" else zone
        )
    if kind.startswith("TIMESTAMP"):
        return edm.DateTime.to_sql_key(value)
    return value


def verify(cur: Any, profile: OracleProfile, plan: dict, directory: Path) -> dict:
    """Stream Oracle rows through the shared disk-backed snapshot comparator."""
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
        result["behavior"] = replay(cur, evidence, oracle=True)

    def read_rows(name: str, columns: dict) -> Iterator[dict]:
        fields = ", ".join(projection(k, c) for k, c in columns.items())
        for row in cur.execute(f"SELECT {fields} FROM {profile.table(name)}"):
            yield {k: decode(v, columns[k]) for k, v in zip(columns, row, strict=True)}

    return compare(plan, directory, result, read_rows, canonical)


def execute_file(cur: Any, path: Path, *, blocks: bool = False) -> None:
    """Execute generated DDL or slash-delimited PL/SQL without SQL*Plus commands."""
    pending: list[str] = []
    with path.open(encoding="utf8") as stream:
        for line in stream:
            if blocks and line.strip() == "/":
                cur.execute("".join(pending))
                pending.clear()
            elif line.strip():
                pending.append(line)
                if not blocks and line.rstrip().endswith(";"):
                    cur.execute("".join(pending).rstrip()[:-1])
                    pending.clear()
    if pending:
        raise ValueError("Incomplete Oracle script.")


def database(directory: Path, connection: str, *, load: bool = False) -> dict:
    """Load only into the authenticated empty schema. Verify before committing rows."""
    plan = json.loads((directory / "mapping.json").read_bytes())
    profile = OracleProfile(plan["schema"])
    if plan["dialect"] != "oracle":
        raise ValueError("Expected an Oracle recipe.")
    for file in FILES:
        if digest(directory / file) != plan["sha256"][file]:
            raise ValueError(f"{file} differs from the generated recipe.")
    config = settings(connection)
    if config["user"].upper() != profile.schema:
        raise ValueError("Connect as the dedicated Oracle schema owner.")
    client = driver()
    phase = "connection"
    try:
        with client.connect(**config) as db, db.cursor() as cur:
            phase = "schema or encoding check"
            owner, encoding = cur.execute(
                "SELECT USER,value FROM nls_database_parameters WHERE parameter='NLS_CHARACTERSET'"
            ).fetchone()
            if owner != profile.schema or encoding != "AL32UTF8":
                raise ValueError
            cur.execute("ALTER SESSION SET NLS_NUMERIC_CHARACTERS = '.,'")
            cur.execute("ALTER SESSION SET NLS_CALENDAR = 'GREGORIAN'")
            creating = (
                load and cur.execute("SELECT 1 FROM user_objects WHERE ROWNUM=1").fetchone() is None
            )
            if creating:
                phase = "schema creation"
                execute_file(cur, directory / "schema.sql")
                execute_file(cur, directory / "constraints.sql")
                phase = "data load"
                execute_file(cur, directory / "data.sql", blocks=True)
                phase = "constraint validation"
                cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            else:
                cur.execute("SET TRANSACTION READ ONLY")
            phase = "verification"
            try:
                result = verify(cur, profile, plan, directory)
            except client.DatabaseError as exc:
                # Immediately after DDL Oracle can assign a snapshot older than the table.
                if creating or getattr(exc.args[0], "code", None) != 1466:
                    raise
                db.rollback()
                time.sleep(1.1)
                cur.execute("SET TRANSACTION READ ONLY")
                result = verify(cur, profile, plan, directory)
            if creating and result["passed"]:
                phase = "commit"
                db.commit()
                phase = "identity synchronization after data commit"
                for statement in identity_statements(profile, plan["tables"]):
                    cur.execute(statement.rstrip(";"))
            else:
                db.rollback()
    except Exception:
        raise ValueError(
            f"Oracle {phase} failed. Check schema, privileges and types. DDL commits independently."
        ) from None
    result["operation"] = "load" if creating else "verify"
    return write_verification(directory, result)
