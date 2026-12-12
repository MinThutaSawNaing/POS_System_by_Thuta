"""Validation and geometry for saved thermal-roll label profiles.

Persistence and branch authorization stay with the application. Both print
formats consume the same resolved geometry, never a mutable global selection.
"""
import math
import re
import hashlib
import json


PROFILE_LIMIT = 50
PRODUCT_LIMIT = 100
LABEL_RUN_LIMIT = 5000


def profiles_revision(branch_id, raw_value, legacy_document=None):
    """Opaque branch-scoped token; persisted bytes are the CAS source of truth."""
    source = raw_value if raw_value is not None else json.dumps(
        legacy_document, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(f'{branch_id}:{source}'.encode('utf-8')).hexdigest()


def bounded_label_selection(product_ids, quantities):
    """Bound work before querying/rendering; deduplicate in selection order.

    Preserve the legacy per-product quantity clamp (1..500), then bound the
    total requested run, including IDs which may not exist in this branch.
    """
    if not product_ids or len(product_ids) > PRODUCT_LIMIT:
        raise ValueError(f'Select between 1 and {PRODUCT_LIMIT} products')
    if any(type(value) is not int or value < 1 for value in product_ids):
        raise ValueError('Invalid product selection')
    ids = list(dict.fromkeys(product_ids))
    counts = {}
    for product_id in ids:
        try:
            qty = int(quantities.get(str(product_id), 1))
        except (TypeError, ValueError, OverflowError):
            qty = 1
        counts[str(product_id)] = max(1, min(qty, 500))
    if sum(counts.values()) > LABEL_RUN_LIMIT:
        raise ValueError(f'Print at most {LABEL_RUN_LIMIT} labels per run')
    return ids, counts
GEOMETRY_LIMITS = {
    'label_width_mm': (10, 200),
    'label_height_mm': (5, 100),
    'label_gap_mm': (0, 20),
    'label_vertical_gap_mm': (0, 20),
    'label_columns': (1, 10),
    'label_offset_x_mm': (0, 10),
    'label_offset_y_mm': (0, 10),
}


def complete_geometry(values):
    geometry = dict(values)
    geometry.setdefault('label_vertical_gap_mm', geometry['label_gap_mm'])
    geometry.setdefault('label_offset_x_mm', 0.0)
    geometry.setdefault('label_offset_y_mm', 0.0)
    geometry['columns'] = geometry['label_columns']
    geometry['gap_mm'] = geometry['label_gap_mm']
    geometry['page_width_mm'] = (
        geometry['label_width_mm'] * geometry['label_columns']
        + geometry['label_gap_mm'] * (geometry['label_columns'] - 1)
    )
    geometry['row_pitch_mm'] = geometry['label_height_mm'] + geometry['label_vertical_gap_mm']
    return geometry


def validate_profiles(document):
    """Return a canonical document or raise ValueError without partial writes."""
    if not isinstance(document, dict):
        raise ValueError('Invalid label profiles')
    profiles = document.get('profiles')
    if not isinstance(profiles, list) or not 1 <= len(profiles) <= PROFILE_LIMIT:
        raise ValueError(f'Use between 1 and {PROFILE_LIMIT} label profiles')
    result, ids, names = [], set(), set()
    for profile in profiles:
        if not isinstance(profile, dict):
            raise ValueError('Invalid label profile')
        profile_id = profile.get('id')
        if not isinstance(profile_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', profile_id):
            raise ValueError('Invalid label profile ID')
        name = profile.get('name')
        printer = profile.get('printer_name', '')
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ValueError('Label profile name must contain 1–80 characters')
        if not isinstance(printer, str) or len(printer.strip()) > 160:
            raise ValueError('Printer reference must be at most 160 characters')
        if profile_id in ids or name.strip().casefold() in names:
            raise ValueError('Label profile IDs and names must be unique')
        ids.add(profile_id)
        names.add(name.strip().casefold())
        enabled = profile.get('enabled', True)
        if type(enabled) is not bool:
            raise ValueError('Invalid label profile enabled status')
        raw = profile.get('geometry')
        if not isinstance(raw, dict):
            raise ValueError('Invalid label profile geometry')
        geometry = {}
        for key, (low, high) in GEOMETRY_LIMITS.items():
            value = raw.get(key, raw.get('label_gap_mm') if key == 'label_vertical_gap_mm' else 0)
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f'Invalid label {key}') from None
            if isinstance(value, bool) or not math.isfinite(number) or not low <= number <= high:
                raise ValueError(f'Invalid label {key}: use a number between {low} and {high}')
            if key == 'label_columns' and not number.is_integer():
                raise ValueError('Labels per row must be a whole number')
            geometry[key] = int(number) if key == 'label_columns' else round(number, 1)
        if (geometry['label_offset_x_mm'] >= geometry['label_width_mm'] - 2
                or geometry['label_offset_y_mm'] >= geometry['label_height_mm'] - 2):
            raise ValueError('Label offsets must leave at least 2 mm of printable space')
        result.append(dict(id=profile_id, name=name.strip(), printer_name=printer.strip(),
                           enabled=enabled, geometry=geometry))
    default_id = document.get('default_profile_id')
    if not any(p['id'] == default_id and p['enabled'] for p in result):
        raise ValueError('Choose an enabled default label profile')
    return {'profiles': result, 'default_profile_id': default_id}


def resolve_profile(document, profile_id=None):
    selected = document['default_profile_id'] if profile_id in (None, '') else profile_id
    for profile in document['profiles']:
        if profile['id'] == selected and profile['enabled']:
            return {**profile, 'geometry': complete_geometry(profile['geometry'])}
    raise ValueError('Label profile is unavailable in this branch. Reload and select a profile.')