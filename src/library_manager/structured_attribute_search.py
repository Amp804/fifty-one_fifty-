"""Versioned predicates compiled into existing Studio catalog queries; no SQL input."""
from __future__ import annotations

import json
from typing import Annotated, Literal, Union
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator
from library_manager.studio import CONFIRMED, PERSON, literal_like


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


Scalar = Union[StrictStr, StrictBool, StrictInt, StrictFloat]


class Predicate(Contract):
    type: Literal['attribute'] = 'attribute'
    field: str = Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')
    op: Literal['exact', 'contains', 'any', 'all', 'exclude', 'min', 'max', 'range', 'missing', 'unknown']
    values: list[Scalar] = Field(default_factory=list, max_length=32)
    unit: str | None = Field(default=None, max_length=120)


class Group(Contract):
    type: Literal['group'] = 'group'
    op: Literal['and', 'or', 'not']
    children: list[Annotated[Union[Predicate, 'Group'], Field(discriminator='type')]] = Field(min_length=1, max_length=32)


Expression = Annotated[Union[Predicate, Group], Field(discriminator='type')]
Group.model_rebuild()


class Search(Contract):
    version: Literal['studio.attributes.v1'] = 'studio.attributes.v1'
    target: Literal['people', 'gallery']
    # One scope deliberately binds the entire expression to one individual.
    person_match: Literal['same_person'] = 'same_person'
    person: Expression | None = None
    classifications: list[Literal['sfw', 'nsfw', 'unclassified']] = Field(default_factory=list, max_length=3)
    q: str = Field(default='', max_length=200)
    root: str = Field(default='', max_length=200)
    offset: int = Field(default=0, ge=0, le=100000)
    limit: int = Field(default=48, ge=1, le=60)

    @model_validator(mode='after')
    def bounds(self):
        count = 0
        def visit(node, depth):
            nonlocal count
            count += 1
            if count > 64 or depth > 6:
                raise ValueError('Use at most 64 nodes and six levels of person conditions.')
            if isinstance(node, Group):
                if node.op == 'not' and len(node.children) != 1:
                    raise ValueError('not requires exactly one child.')
                for child in node.children:
                    visit(child, depth + 1)
        if self.person is not None:
            visit(self.person, 1)
        if self.target == 'people' and self.root:
            raise ValueError('Root filtering applies to gallery searches only.')
        return self


def compile_person(db, expression):
    """Return a predicate on the fixed identities alias i and bound parameters."""
    definitions = {r['attribute_key']: r for r in db.fetch_all(
        'SELECT attribute_key,kind,units_json FROM studio_person_attribute_definitions')}

    def leaf(p):
        definition = definitions.get(p.field)
        if definition is None:
            raise ValueError(f'Unknown attribute field: {p.field}')
        values, kind = p.values, definition['kind']
        units = json.loads(definition['units_json'])
        state_sql = 'SELECT identity_id FROM studio_person_attribute_values WHERE attribute_key=?'
        if p.op in {'missing', 'unknown'}:
            if values or p.unit is not None:
                raise ValueError(f'{p.field}: state operators accept no values or units.')
            return (f'i.identity_id NOT IN ({state_sql})' if p.op == 'missing' else
                    f"i.identity_id IN ({state_sql} AND state='unknown')"), [p.field]
        expected = 2 if p.op == 'range' else 1
        if not values or (p.op not in {'any', 'all', 'exclude'} and len(values) != expected):
            raise ValueError(f'{p.field}: invalid value count for {p.op}.')
        numeric = kind in {'number', 'measurement', 'range'}
        if p.op in {'min', 'max', 'range'} and not numeric:
            raise ValueError(f'{p.field}: numeric operator requires a numeric field.')
        if p.op == 'contains' and kind not in {'text', 'single', 'multi'}:
            raise ValueError(f'{p.field}: contains requires text.')
        column = 'number_value' if numeric else 'text_value'
        normalized = []
        for value in values:
            if numeric:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or abs(value) > 1e9:
                    raise ValueError(f'{p.field}: a finite number within the supported range is required.')
                if units and p.unit not in units or not units and p.unit is not None:
                    raise ValueError(f'{p.field}: choose a supported unit.')
                if p.field == 'height':
                    value *= {'cm': 1, 'm': 100, 'in': 2.54, 'ft': 30.48}[p.unit]
                    if not 0 < value <= 1000:
                        raise ValueError('Height must be positive and at most 1000 cm.')
            elif kind == 'boolean':
                if type(value) is not bool or p.unit is not None:
                    raise ValueError(f'{p.field}: a boolean without units is required.')
                value = str(value).lower()
            else:
                if not isinstance(value, str) or not value.strip() or len(value) > 500 or p.unit is not None:
                    raise ValueError(f'{p.field}: nonempty text without units is required.')
                value = value.strip().casefold()
            normalized.append(value)
        if p.op == 'range' and normalized[0] > normalized[1]:
            raise ValueError(f'{p.field}: minimum exceeds maximum.')
        # A stored range matches only if the whole recorded interval satisfies
        # the requested bound, never by arbitrarily matching either endpoint.
        def term(op, value, ordinal=None):
            sql = f'SELECT identity_id FROM studio_person_attribute_terms WHERE attribute_key=? AND {column} {op} ?'
            params = [p.field, value]
            if ordinal is not None:
                sql += ' AND ordinal=?'; params.append(ordinal)
            if numeric and units and p.field != 'height':
                sql += ' AND identity_id IN (SELECT identity_id FROM studio_person_attribute_values WHERE attribute_key=? AND unit=?)'
                params.extend([p.field, p.unit])
            return f'i.identity_id IN ({sql})', params
        if p.op in {'min', 'max', 'range'}:
            parts, args = [], []
            for op, value, ordinal in ([('>=', normalized[0], 0)] if p.op == 'min' else
                                       [('<=', normalized[0], 1)] if p.op == 'max' else
                                       [('>=', normalized[0], 0), ('<=', normalized[1], 1)]):
                clause, params = term(op, value, ordinal if kind == 'range' else None)
                parts.append(clause); args.extend(params)
            return '(' + ' AND '.join(parts) + ')', args
        if p.op == 'contains':
            # Bound literal substring; wildcard characters are not query syntax.
            sql = f'i.identity_id IN (SELECT identity_id FROM studio_person_attribute_terms WHERE attribute_key=? AND text_value LIKE ? ESCAPE \'!\')'
            return sql, [p.field, '%' + literal_like(normalized[0]) + '%']
        if kind == 'range':
            raise ValueError(f'{p.field}: recorded ranges support min, max, range and state operators.')
        parts, args = [], []
        for value in dict.fromkeys(normalized):
            clause, params = term('=', value)
            parts.append(clause); args.extend(params)
        sql = '(' + (' AND ' if p.op == 'all' else ' OR ').join(parts) + ')'
        return ('NOT ' + sql if p.op == 'exclude' else sql), args

    def visit(node):
        if isinstance(node, Predicate):
            return leaf(node)
        parts, args = [], []
        for child in node.children:
            sql, params = visit(child)
            parts.append(sql); args.extend(params)
        sql = '(' + (' AND ' if node.op == 'and' else ' OR ').join(parts) + ')'
        return ('NOT ' + sql if node.op == 'not' else sql), args
    return visit(expression)


def image_classes(alias, classes):
    parts, args = [], []
    for value in dict.fromkeys(classes):
        if value == 'unclassified':
            parts.append(f"NOT EXISTS (SELECT 1 FROM studio_image_classifications c WHERE c.file_id={alias}.file_id AND c.classification IN ('sfw','nsfw'))")
        else:
            parts.append(f'EXISTS (SELECT 1 FROM studio_image_classifications c WHERE c.file_id={alias}.file_id AND c.classification=?)')
            args.append(value)
    return '(' + ' OR '.join(parts) + ')', args


def gallery_predicate(db, search):
    parts, args = [], []
    if search.person is not None:
        sql, params = compile_person(db, search.person)
        parts.append(f'f.file_id IN (SELECT l.file_id FROM file_identity_links l JOIN identities i ON i.identity_id=l.identity_id WHERE {PERSON} AND {CONFIRMED} AND ({sql}))')
        args.extend(params)
    if search.classifications:
        sql, params = image_classes('f', search.classifications)
        parts.append(sql); args.extend(params)
    return '(' + ' AND '.join(parts or ['1=1']) + ')', args
