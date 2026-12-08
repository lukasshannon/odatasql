"""Enforce constant duration lists while preserving the row's original duration text."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from odatasql.edm import Duration
from odatasql.sqlite.storage.columns import literal, q

if TYPE_CHECKING:
    from odatasql.sqlite.storage.allowed_values import AllowedValues
    from odatasql.sqlite.storage.columns import Column


def elapsed_seconds(value: str) -> str:
    """SQL scalar subquery returning exact signed seconds for a validated duration."""

    # Extract the four unsigned component strings once. An absent unit contributes zero.
    def unit(end: str, start: str) -> str:
        return (
            f"CASE WHEN {end}>0 THEN ltrim(substr(body,{start}+1,{end}-{start}-1),'0') ELSE '' END"
        )

    days = unit("d", "1")
    hours = unit("h", "t")
    minutes = unit("m", "max(t,h)")
    seconds = unit("(CASE WHEN dot>0 THEN dot ELSE s END)", "max(t,h,m)")
    # Read twelve decimal digits at a time, starting with the least significant.
    # Even a full block of days times 86400 fits in a signed 64-bit integer.
    return f"""(
        WITH RECURSIVE input(body) AS (SELECT upper(ltrim({value},'+-'))),
        positions AS (
            SELECT body, instr(body,'D') AS d, instr(body,'T') AS t, instr(body,'H') AS h,
                   instr(body,'M') AS m, instr(body,'S') AS s, instr(body,'.') AS dot FROM input
        ),
        parts(days,hours,minutes,seconds,fraction) AS (
            SELECT {days}, {hours}, {minutes}, {seconds},
                   CASE WHEN dot>0 THEN rtrim(substr(body,dot+1,s-dot-1),'0') ELSE '' END
            FROM positions
        ),
        blocks(pos, subtotal, low_digits) AS (
            VALUES(0, 0, '')
            UNION ALL
            SELECT pos+12, subtotal/1000000000000
                   + substr(days,-pos-12,12)*86400 + substr(hours,-pos-12,12)*3600
                   + substr(minutes,-pos-12,12)*60 + CAST(substr(seconds,-pos-12,12) AS INTEGER),
                   CASE WHEN pos=0 THEN '' ELSE printf('%012d',subtotal%1000000000000)||low_digits END
            FROM blocks, parts WHERE pos<max(length(days),length(hours),length(minutes),length(seconds))
        )
        SELECT (CASE WHEN substr({value},1,1)='-' AND (subtotal<>0 OR fraction<>'') THEN '-' ELSE '' END)
               ||subtotal||low_digits||(CASE WHEN fraction<>'' THEN '.'||fraction ELSE '' END)
        FROM blocks, parts WHERE pos>=max(length(days),length(hours),length(minutes),length(seconds))
    )"""


def duration_checks(
    table: str, descriptor: Column, rules: Sequence[AllowedValues], triggers: list[str]
) -> list[str]:
    """Install duration comparison triggers and return any required null check."""
    column = descriptor.name
    allowed = set(rules[0].values).intersection(*(rule.values for rule in rules[1:]))
    if descriptor.default is not None and (
        not isinstance(descriptor.default, str)
        or format(Duration.total_seconds(descriptor.default), "f") not in allowed
    ):
        raise ValueError(f"{table}.{column}: DefaultValue violates the column constraints")

    nullable = None in allowed
    allowed.discard(None)
    if not allowed:
        return [f"{q(column)} IS NULL" if nullable else "0"]

    new_value = "NEW." + q(column)
    accepted = ", ".join(map(literal, sorted(allowed)))
    error = literal(f"{table}.{column} violates AllowedValues")
    for action, event in (("insert", "INSERT"), ("update", "UPDATE OF " + q(column))):
        name = q(f"@duration-domain/{action}/{table}/{column}")
        triggers.append(
            f"CREATE TRIGGER {name} AFTER {event} ON {q(table)} WHEN {new_value} IS NOT NULL BEGIN\n"
            f"    SELECT RAISE(ABORT,{error}) WHERE {elapsed_seconds(new_value)} NOT IN ({accepted});\nEND;"
        )
    return [] if nullable else [f"{q(column)} IS NOT NULL"]
