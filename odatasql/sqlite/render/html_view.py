"""Self-contained, offline HTML view of a compiled recipe."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator
from html import escape

from odatasql.provenance.detection import html as provenance_html
from odatasql.provenance.render import annotation_details, source_html
from odatasql.sqlite import MappingReport
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.diagram import (
    ForeignKey,
    foreign_keys,
    nullable_columns,
    schema_names,
    schema_objects,
)
from odatasql.sqlite.render.property_mapping import PropertyMappings
from odatasql.sqlite.storage.choices import choice_storage_type
from odatasql.sqlite.storage.columns import literal, q
from odatasql.sqlite.storage.identifiers import SqlNames

STYLE = """
* {
  box-sizing: border-box;
}
body {
  margin: 0;
  color: #19313a;
  background: #f8faf9;
  font:
    16px/1.5 'Segoe UI',
    sans-serif;
}
main {
  max-width: 100rem;
  margin: auto;
  padding: clamp(0.8rem, 3vw, 3rem);
}
header,
footer {
  display: flex;
  gap: 1rem;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
}
h1 {
  margin: 0;
  font-size: clamp(1.7rem, 3vw, 2.6rem);
}
p {
  margin: 0.4rem 0 1rem;
}
a {
  color: #155578;
}
code {
  font:
    0.94em Consolas,
    monospace;
  overflow-wrap: anywhere;
}
table {
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
}
th,
td {
  text-align: left;
  vertical-align: top;
  padding: 0.55rem 1rem;
  overflow-wrap: anywhere;
}
thead th {
  color: white;
  background: #164e63;
}
thead th + th {
  background: #794724;
}
tbody th {
  background: white;
  border-top: 1px solid #c1ced1;
}
td {
  border-bottom: 1px solid #d1dbdd;
  background: #eef7fa;
}
td + td {
  background: #fff7eb;
  border-left: 3px solid white;
}
td small,
td a {
  display: block;
}
td small {
  color: #3e5660;
}
td a {
  text-decoration: none;
}
a:hover {
  text-decoration: underline;
}
.objects {
  position: relative;
  isolation: isolate;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 19rem), 1fr));
  gap: 2.4rem;
  padding: 1.2rem;
  align-items: start;
}
.objects > svg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  z-index: -1;
}
article {
  padding: 0.8rem;
  border: 1px solid #a88462;
  border-radius: 6px;
  background: #fff8ef;
  overflow-wrap: anywhere;
}
article h3 {
  margin: 0 0 0.6rem;
}
article h3 small {
  font-size: 0.75em;
  font-weight: normal;
}
ul {
  padding: 0;
  margin: 0;
  list-style: none;
}
li {
  padding: 0.25rem 0;
}
.keys {
  border-top: 1px solid #c9b9a7;
  margin-top: 0.5rem;
  padding-top: 0.4rem;
}
:target {
  outline: 3px solid #227397;
  outline-offset: 2px;
}
footer {
  justify-content: start;
  margin-top: 1.5rem;
}
@media (max-width: 620px) {
  body {
    font-size: 14px;
  }
  th,
  td {
    padding: 0.45rem;
  }
}
"""


# Draw in the gutters so links never cover column names. Fragment links remain
# usable without scripting, including for very large diagrams and print views.
CONNECTORS = """
<svg aria-hidden="true" focusable="false" xmlns="http://www.w3.org/2000/svg">
<defs><marker id="arrow" markerWidth="6" markerHeight="6" refX="6" refY="3" orient="auto">
<path d="M0 0 L6 3 L0 6" fill="none" stroke="#546c74"/></marker></defs><g></g></svg>"""

DRAW = """
<script>
const grid = document.querySelector('.objects');
function draw() {
  const layer = grid.querySelector('svg g');
  const origin = grid.getBoundingClientRect();
  const paths = document.createDocumentFragment();
  for (const link of grid.querySelectorAll('.keys a')) {
    const card = link.closest('article').getBoundingClientRect();
    const target = document.querySelector(link.hash).closest('article').getBoundingClientRect();
    const startY = link.getBoundingClientRect().top - origin.top + 8;
    const endY = target.top - origin.top + 16;
    const side = target.left > card.left ? 1 : -1;
    const x = (side === 1 ? card.right : card.left) - origin.left;
    const sameColumn = Math.abs(card.left - target.left) < 1;
    const endX = (sameColumn || side === 1 ? target.left : target.right) - origin.left;
    const bend = x + side * 12;
    const channel = target.top - origin.top - 10;
    const approach = endX + (sameColumn ? -12 : -side * 12);
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    line.setAttribute(
      'd',
      sameColumn
        ? `M ${x} ${startY} H ${bend} V ${endY} H ${endX}`
        : `M ${x} ${startY} H ${bend} V ${channel} H ${approach} V ${endY} H ${endX}`,
    );
    line.setAttribute('fill', 'none');
    line.setAttribute('stroke', '#546c74');
    line.setAttribute('marker-end', 'url(#arrow)');
    if (link.closest('li').classList.contains('lookup'))
      line.setAttribute('stroke-dasharray', '4 3');
    paths.append(line);
  }
  layer.replaceChildren(paths);
}
new ResizeObserver(draw).observe(grid);
</script>
"""


def code(text: str) -> str:
    """Escape model text before placing it inside an HTML code element."""
    return "<code>" + escape(text) + "</code>"


def recursive_query(mapping: dict, columns: Iterable[str]) -> str:
    """Read recursive items depth first, grouping siblings by collection member and ordinal."""
    table = "main." + q(mapping["collection_table"])
    recursion = mapping["recursion"]
    parent = q(recursion["parent_column"])
    node = q(recursion["node_column"])
    member = q(recursion["member_column"])
    ordinal = q(mapping["position"])
    owner = [q(column) for column in mapping["owner_columns"]]
    aliases = SqlNames(columns)
    depth = q(aliases.claim("depth"))
    path = q(aliases.claim("sort_path"))
    same_owner = " AND ".join(f"child.{key} = tree.{key}" for key in owner)
    # Carry only the composite item identity through the recursion. Fetch its payload
    # once the traversal has determined the depth and ordering key.
    identity = ", ".join([*owner, node])
    child_identity = ", ".join(f"child.{key}" for key in [*owner, node])
    ordering = ", ".join(f"tree.{key}" for key in [*owner, path])
    # A fixed-width decimal segment sorts nonnegative Int64 ordinals numerically.
    # Hex-encoded member names keep branch names separate from path delimiters.
    return f"""WITH RECURSIVE tree AS (
    SELECT {identity}, 0 AS {depth}, printf('%019d', root.{ordinal}) AS {path}
    FROM {table} AS root WHERE root.{parent} = {int(recursion["root_parent"])}
    UNION ALL
    SELECT {child_identity}, tree.{depth} + 1,
           tree.{path} || '/' || hex(child.{member}) || ':' || printf('%019d', child.{ordinal})
    FROM tree JOIN {table} AS child
      ON {same_owner} AND child.{parent} = tree.{node}
)
SELECT item.*, tree.{depth}, tree.{path}
FROM tree JOIN {table} AS item USING ({identity})
ORDER BY {ordering};"""


class SqlObjects:
    """Index the compiled database so property rows and foreign keys share the same link targets."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.objects = schema_objects(db)
        self.ids: dict[tuple[str, str | None], str] = {}
        self.columns: dict[str, list[sqlite3.Row]] = {}
        self.nullable: dict[str, set[str]] = {}
        self.types: dict[tuple[str, str], str] = {}
        self.keys: dict[str, list[ForeignKey]] = {}
        names = schema_names(self.objects)
        for i, (name, kind) in enumerate(self.objects):
            self.ids[name, None] = f"t{i}"
            self.keys[name] = list(foreign_keys(db, name, names))
            self.columns[name] = db.execute(f"PRAGMA main.table_xinfo({q(name)})").fetchall()
            self.nullable[name] = nullable_columns(db, name, kind, self.columns[name])
            for col in self.columns[name]:
                self.ids[name, col["name"]] = f"t{i}-c{col['cid']}"
                self.types[name, col["name"]] = col["type"]

    def link(self, table: str, column: str | None = None) -> str:
        """Link to a physical table or column using its document-local fragment ID."""
        name = table
        if column is not None:
            name += "." + column
            if typ := self.types[table, column]:
                name += " · " + typ
        return f'<a href="#{self.ids[table, column]}">{code(name)}</a>'

    def cards(self, report: MappingReport) -> Iterator[str]:
        """Yield table and view cards with column types, ordered keys, and reference links."""
        lookups = defaultdict(list)
        for enum in report.get("enumerations", {}).values():
            for field in enum["columns"]:
                table, column = field["table"], field["column"]
                aliases = SqlNames(col["name"] for col in self.columns[table])
                name_alias = aliases.claim("enum_name")
                code_alias = aliases.claim("selected_code")
                # VALUES view columns have no affinity. Removing the source column's
                # affinity lets SQLite index the integer lookup by value as well as canonicality.
                query = (
                    f"SELECT src.*, member.name AS {q(name_alias)}, src.{q(column)} AS {q(code_alias)}\n"
                    f"FROM {q(table)} AS src\n"
                    f"LEFT JOIN {q(enum['view'])} AS member\n"
                    f"    ON member.value = +src.{q(column)} AND member.is_canonical = 1;"
                )
                lookups[table].append(
                    f'{code(column)} → {self.link(enum["view"], "value")} (enum lookup)'
                    "<details><summary>Query exact enum names in SQLite</summary>"
                    f"<pre>{code(query)}</pre></details>"
                )
        for collection in report.get("collections", ()):
            if "recursion" in collection:
                table = collection["collection_table"]
                query = recursive_query(collection, (col["name"] for col in self.columns[table]))
                lookups[table].append(
                    "<details><summary>Read recursive items in SQLite</summary>"
                    f"<pre>{code(query)}</pre></details>"
                )
        collations = {
            (entry["table"], entry["column"]): entry
            for entry in report.get("application_collations", ())
        }
        for name, kind in self.objects:
            lines = [
                f'<article id="{self.ids[name, None]}"><h3>{code(name)} <small>{kind}</small></h3><ul>'
            ]
            marks = defaultdict(list)
            relationships = []
            for foreign_key in self.keys[name]:
                for column, mark in foreign_key.column_marks():
                    marks[column].append(mark)
                child = ", ".join(field["from"] for field in foreign_key.fields)
                parent = ", ".join(foreign_key.target_columns)
                target_link = self.link(foreign_key.target_table)
                relationships.append(
                    f'FK{foreign_key.number} · {code(child)} → {target_link} {code("(" + parent + ")")}{foreign_key.action_details()}'
                )
            columns = self.columns[name]
            composite = sum(bool(c["pk"]) for c in columns) > 1
            for col in columns:
                key = col["name"]
                flags = marks[key]
                if col["pk"]:
                    flags.insert(0, f'PK{col["pk"]}' if composite else "PK")
                details = [col["type"]]
                if collation := collations.get((name, key)):
                    details.append(
                        f'SQLite compares using {collation["sqlite_collation"]}. '
                        f'The application must supply service collation {collation["source_collation"]}.'
                    )
                if guard := report.get("required_when_present", {}).get(name, {}).get(key):
                    details.append(f"required when {guard} = 1, NULL when {guard} = 0")
                elif guard := report.get("optional_when_present", {}).get(name, {}).get(key):
                    details.append(f"nullable when {guard} = 1, NULL when {guard} = 0")
                elif key in self.nullable[name]:
                    details.append("nullable")
                if col["hidden"] in (2, 3):
                    details.append("generated")
                if col["dflt_value"] is not None:
                    details.append("default " + col["dflt_value"])
                text = " · ".join(escape(part) for part in details if part)
                lines.append(
                    f'<li id="{self.ids[name, key]}"><strong>{" / ".join(flags)}</strong> {code(key)} {text}</li>'
                )
            lines.append("</ul>")
            links = ["<li>" + link + "</li>" for link in relationships]
            links.extend('<li class="lookup">' + link + "</li>" for link in lookups[name])
            if links:
                lines.append('<ul class="keys">' + "".join(links) + "</ul>")
            yield "".join(lines) + "</article>"


def choice_details(choice: dict, labels_table: str, objects: SqlObjects) -> str:
    """Show option codes and language-specific labels beside the matching source property."""
    options = []
    for option in choice["options"]:
        translations = ", ".join(
            f'{escape(label["label"].replace(chr(0), "␀")) or "<em>Empty label</em>"} (LCID {label["language"]})'
            for label in option["labels"]
        )
        state = f' · State {option["state"]}' if option.get("state") is not None else ""
        if option.get("default_status") is not None:
            state += f' · Default status reason {option["default_status"]}'
        options.append(
            f'<li style="white-space:pre-wrap">{option["value"]} · {translations or "No label supplied"}{state}</li>'
        )
    global_set = choice.get("global_option_set")
    origin = f"<p>Global option set {code(global_set)}</p>" if global_set else ""
    return (
        f'<details><summary>{escape(choice["kind"])} choices ({len(options)})</summary>{origin}'
        f'{objects.link(labels_table)}<ul>{"".join(options)}</ul></details>'
    )


def choice_query(
    entity: str,
    field: str,
    storage: dict,
    labels_table: str,
    entity_columns: list[sqlite3.Row],
    *,
    values_table: str,
    value_columns: Iterable[str],
    kind: str,
) -> str:
    """Join stored Choice codes to their localized labels within the entity's subtype."""
    column = q(storage["column"])
    tables = [f'FROM {q(storage["table"])} AS src']
    parent = "src"
    for index, join in enumerate(storage["joins"]):
        child = f"subtype{index}"
        match = " AND ".join(
            f"{child}.{q(local)} = {parent}.{q(remote)}" for local, remote in join["columns"]
        )
        tables.append(f'JOIN {q(join["table"])} AS {child} ON {match}')
        parent = child
    names = SqlNames(col["name"] for col in entity_columns)
    projection = f"{parent}.*"
    if storage["joins"]:
        projection += f", src.{column} AS {q(names.claim(storage['column']))}"
    selected = f"src.{column}"
    match_value = f"opt.value = {selected}"
    if kind == "MultiSelectPicklist":
        # Older json_each versions truncate a string at an escaped NUL. Reserve
        # uN for NUL and escape literal u as uU before JSON quoting and splitting.
        quoted = f"""json_quote(replace({selected}, 'u', 'uU'))"""
        escaped = rf"""replace({quoted}, '\u0000', 'uN')"""
        tokens = f"""'[' || replace({escaped}, ',', '","') || ']'"""
        tables.append(f"LEFT JOIN json_each({tokens}) AS token ON trim(token.value) <> ''")
        selected = "trim(replace(replace(token.value, 'uN', char(0)), 'uU', 'u'))"
        # Probe the integer primary key, then reject spellings SQLite would coerce (e.g. '1x').
        match_value = (
            f"opt.value = CAST({selected} AS INTEGER)\n"
            f"    AND CAST(opt.value AS TEXT) = {selected}"
        )
    projection += f", {selected} AS {q(names.claim('selected_code'))}, labels.label AS {q(names.claim('label'))}"
    if kind == "MultiSelectPicklist":
        projection += f", token.key AS {q(names.claim('selection_index'))}"
    related_column = {"Status": "state", "State": "default_status"}.get(kind)
    if related_column and related_column in value_columns:
        alias = "status_state" if kind == "Status" else "default_status"
        projection += f", opt.{q(related_column)} AS {q(names.claim(alias))}"
    projection += f", opt.value AS {q(names.claim('captured_code'))}"
    tables.append(
        f"LEFT JOIN {q(values_table)} AS opt ON opt.entity = {literal(entity)} "
        f"AND opt.property = {literal(field)} AND {match_value}"
    )
    ordering = ""
    if kind == "MultiSelectPicklist":
        keys = sorted((col for col in entity_columns if col["pk"]), key=lambda col: col["pk"])
        terms = [f"{parent}.{q(col['name'])}" for col in keys]
        ordering = "\nORDER BY " + ", ".join([*terms, "token.key"])
    source = "\n".join(tables)
    return f"""SELECT {projection}
{source}
LEFT JOIN {q(labels_table)} AS labels
    ON labels.entity = opt.entity AND labels.property = opt.property
    AND labels.value = opt.value
    AND labels.language = :language{ordering};"""


def allowed_value_coverage(report: MappingReport, objects: SqlObjects) -> Iterator[str]:
    """Show each AllowedValues target and where its domain can be enforced."""
    applied = report.get("allowed_values", ())
    application = report.get("application_allowed_values", ())
    unmapped = report.get("unmapped_allowed_values", ())
    domains = report.get("allowed_value_domains", {})
    if not (applied or application or unmapped or domains):
        return
    yield "<details><summary>AllowedValues coverage</summary>"
    if applied:
        yield "<p>Enforced by SQLite</p><ul>"
        for rule in applied:
            column = objects.link(rule["table"], rule["column"])
            yield f'<li>{code(rule["target"])} → {column}</li>'
        yield "</ul>"
    if application:
        yield "<p>Requires application evaluation</p><ul>"
        for rule in application:
            qualifier = rule.get("qualifier")
            target = rule["target"] if qualifier is None else f'{rule["target"]}#{qualifier}'
            yield f'<li>{code(target)} · {escape(rule["reason"])}</li>'
        yield "</ul>"
    if unmapped:
        yield "<p>No mapped SQLite column</p><ul>"
        for target in unmapped:
            yield f"<li>{code(target)}</li>"
        yield "</ul>"
    if domains:
        yield "<p>Declared value lists</p>"
        for target, domain in domains.items():
            literals = domain["literals"]
            yield (
                f'<details><summary>{code(target)} · {code(domain["primitive_type"])} '
                f"({len(literals)})</summary>"
            )
            if literals:
                yield "<ul>"
                for literal in literals:
                    kind, text = literal["kind"], literal["text"]
                    if kind == "String":
                        text = json.dumps(text, ensure_ascii=False)
                    value = f"{escape(kind)} {code(text)}" if kind != "Null" else "Null"
                    if description := literal.get("description"):
                        value += " · " + escape(description)
                    descriptions = literal.get("qualified_descriptions", {})
                    if descriptions:
                        items = "".join(
                            f"<li>{code(qualifier)} · {escape(text)}</li>"
                            for qualifier, text in descriptions.items()
                        )
                        value += f"<ul>{items}</ul>"
                    yield f"<li>{value}</li>"
                yield "</ul>"
            else:
                yield "<p>Empty value list</p>"
            yield "</details>"
    yield "</details>"


def feature_coverage_view(report: MappingReport, objects: SqlObjects) -> Iterator[str]:
    """Render the same coverage rows and counts as mapping.json."""
    coverage = report.get("coverage")
    if not coverage:
        return
    labels = {
        "sqlite_enforced": "Enforced by SQLite",
        "codec_validated": "Validated by a codec",
        "loader_required": "Loader required",
        "application_required": "Application required",
        "unavailable": "Missing input",
        "unmapped": "No storage target",
        "unclassified": "Unclassified",
        "mapped": "Mapped storage",
        "metadata_only": "Metadata only",
    }
    yield '<details id="feature-coverage"><summary>Per-feature coverage</summary>'
    yield "<p>Mapped storage identifies a destination. Enforcement is reported separately.</p>"
    for status, label in labels.items():
        if count := coverage["counts"].get(status):
            yield f"<details><summary>{escape(label)} ({count})</summary><ul>"
            for entry in coverage["features"]:
                if entry["status"] != status:
                    continue
                feature = entry["feature"]
                if qualifier := entry.get("qualifier"):
                    feature += f"#{qualifier}"
                value = f' = {code(entry["value"])}' if entry.get("value") is not None else ""
                origin = f' · {escape(entry["origin"].capitalize())}' if "origin" in entry else ""
                targets = ", ".join(
                    objects.link(item["object"], item["column"]) for item in entry["targets"]
                )
                storage = f" · {targets}" if targets else ""
                yield (
                    f'<li>{code(entry["target"])} · {code(feature)}{value}{origin} · '
                    f'{escape(entry["reason"])}{storage}</li>'
                )
            yield "</ul></details>"
    yield "</details>"


def missing_inputs(report: MappingReport) -> Iterator[str]:
    """Identify external schema or annotation selections omitted from the compiled recipe."""
    for key, title, selectors in (
        ("unresolved_includes", "Missing schema inputs", (("namespace", "Namespace"),)),
        (
            "unresolved_annotation_includes",
            "Missing annotation inputs",
            (
                ("term_namespace", "Term namespace"),
                ("target_namespace", "Target namespace"),
                ("qualifier", "Qualifier"),
            ),
        ),
    ):
        if includes := report.get(key):
            yield (
                f"<details><summary>{title}</summary>"
                "<p>Supply each missing document with <code>--reference URI FILE</code> "
                "and compile again to include its selected declarations.</p><ul>"
            )
            for include in includes:
                selected = " · ".join(
                    f"{label} {code(include[field])}"
                    for field, label in selectors
                    if include.get(field) is not None
                )
                yield (
                    f'<li>{code(include["uri"])} · {selected} '
                    f'(referenced by {code(include["document"])})</li>'
                )
            yield "</ul></details>"


def schema_html(db: sqlite3.Connection, model: Model | None, report: MappingReport) -> str:
    """Render property mappings and their SQLite targets as a standalone offline document.

    The connection must contain the compiled schema and use sqlite3.Row for named
    PRAGMA fields. Pass the source model to include its property-by-property mapping.
    """
    objects = SqlObjects(db)
    lines = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<title>OData to SQLite · Property mapping</title>",
        f"<style>{STYLE}</style></head><body><main>",
        '<header><h1>OData → SQLite</h1><a href="#physical">SQLite tables and keys ↓</a></header>',
        "<p>Follow each source property across to its storage. Select a SQL name to see its columns and keys.</p>",
    ]
    if (status := report.get("capture_status")) in ("running", "incomplete"):
        lines.append(
            f"<p><strong>Capture status: {escape(status)}.</strong> "
            "This recipe uses the verified metadata available before the survey finished.</p>"
        )
    if pragmas := report.get("required_pragmas"):
        settings = "\n".join(f"PRAGMA {name} = {value};" for name, value in pragmas.items())
        lines.append(
            "<details><summary>SQLite connection settings</summary>"
            "<p>Run these statements on every writing connection before starting a transaction.</p>"
            f"<pre>{code(settings)}</pre></details>"
        )
    lines.append(source_html(report))
    if "provenance" in report:
        lines.append(provenance_html(report["provenance"]))
    lines.extend(missing_inputs(report))
    lines.extend(feature_coverage_view(report, objects))
    lines.extend(allowed_value_coverage(report, objects))
    if inventory := report.get("choice_inventory"):
        matched = inventory["matched_entity_sets"]
        unmatched = inventory["unmatched_entity_sets"]
        lines.append(
            f"<details><summary>Dataverse Choice coverage · {len(matched)} of "
            f"{len(matched) + len(unmatched)} entity sets matched</summary>"
        )
        for label, sets in (
            ("Matched to a table definition", matched),
            ("Choice coverage unknown", unmatched),
        ):
            if sets:
                lines.append(f"<p>{label}</p><ul>")
                lines.extend(f"<li>{code(name)}</li>" for name in sets)
                lines.append("</ul>")
        lines.append("</details>")
    lines.extend(
        [
            '<table aria-label="OData property mappings"><thead><tr><th scope="col">OData model · input</th>',
            '<th scope="col">SQLite storage · output</th></tr></thead>',
        ]
    )
    choices = report.get("choices", {})
    values_table = choices.get("values_table", "")
    value_columns = {col["name"] for col in objects.columns.get(values_table, [])}
    unmapped_choices = choices.get("unmapped_fields", {})
    remaining = {entity: dict(fields) for entity, fields in choices.get("fields", {}).items()}
    if model is not None:
        for group, rows in PropertyMappings(model, report).groups():
            details = annotation_details(report, group)
            heading = (
                f'<th scope="rowgroup">{escape(group)}</th><th>{details}</th>'
                if details
                else f'<th scope="rowgroup" colspan="2">{escape(group)}</th>'
            )
            lines.append(f"<tbody><tr>{heading}</tr>")
            for row in rows:
                targets = "".join(objects.link(*target) for target in row.targets)
                if choice := remaining.get(group, {}).pop(row.source, None):
                    targets += choice_details(choice, choices["labels_table"], objects)
                    if row.source in unmapped_choices.get(group, ()):
                        targets += "<small>No mapped entity column for this Choice.</small>"
                    storage = choices.get("storage", {}).get(group, {}).get(row.source)
                    if "storage" not in choices:
                        entity = report["entities"].get(group, {})
                        if field := entity.get("properties", {}).get(row.source):
                            storage = {
                                "table": entity["table"],
                                "column": field["column"],
                                "joins": [],
                            }
                    if storage:
                        expected_type = choice_storage_type(choice["kind"])
                        actual_type = objects.types[storage["table"], storage["column"]]
                        if actual_type == expected_type:
                            query = choice_query(
                                group,
                                row.source,
                                storage,
                                choices["labels_table"],
                                objects.columns[report["entities"][group]["table"]],
                                kind=choice["kind"],
                                values_table=values_table,
                                value_columns=value_columns,
                            )
                            targets += (
                                "<details><summary>Query selected labels in SQLite</summary>"
                                "<p>Bind :language to a locale ID, such as 1033 for US English. "
                                "A captured code with a NULL label has no translation for that locale.</p>"
                                f'<pre style="white-space:pre-wrap">{code(query)}</pre></details>'
                            )
                        else:
                            targets += (
                                f"<small>Choice lookup requires {code(expected_type)}. "
                                f"The mapped column stores {code(actual_type)}.</small>"
                            )
                if row.note:
                    targets += "<small>" + escape(row.note) + "</small>"
                label = f"{row.source} ({row.occurrence})" if row.occurrence else row.source
                lines.append(
                    f"<tr><td>{code(label)}<small>{escape(row.edm_type)}</small>{annotation_details(report, row.declaration)}</td>"
                    f"<td>{targets or 'No physical storage in this recipe.'}</td></tr>"
                )
            lines.append("</tbody>")
    for entity, fields in remaining.items():
        if fields:
            lines.append(
                f'<tbody><tr><th scope="rowgroup" colspan="2">{escape(entity)} · Additional choice metadata</th></tr>'
            )
            for field, choice in fields.items():
                details = choice_details(choice, choices["labels_table"], objects)
                if field in unmapped_choices.get(entity, ()):
                    details += "<small>No mapped entity column for this Choice.</small>"
                lines.append(f"<tr><td>{code(field)}</td><td>{details}</td></tr>")
            lines.append("</tbody>")
    lines.extend(
        [
            '</table><h2 id="physical">SQLite tables and foreign keys</h2>',
            "<p>PK marks a primary key and FK marks a foreign key. Arrows point to the referenced table.</p>",
            '<div class="objects">',
            CONNECTORS,
            *objects.cards(report),
            "</div>",
            DRAW,
            "<footer>",
            '<a href="schema.sql">SQLite DDL</a><a href="mapping.json">Mapping report</a>',
            '<a href="schema.md">Relationship diagram (Mermaid)</a></footer></main></body></html>',
            "",
        ]
    )
    return "\n".join(lines)
