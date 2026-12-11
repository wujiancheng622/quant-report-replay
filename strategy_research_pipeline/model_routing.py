"""Load model routes with explicit options taking precedence over the environment."""

import json
import os
from pathlib import Path
import re


DEFAULT_CONFIG = Path(__file__).with_name('model_routing_config.json')
BACKENDS = {'codex_cli', 'opencode_cli'}
GEMINI_BACKENDS = {'gemini_web', 'agy_cli'}
PLUGGABLE_STAGES = {'design_review', 'coding', 'audit'}
OPTIONAL_STAGES = {'gemini'}
FIELDS = {
    'design_review': ('backend', 'model', 'effort'),
    'coding': ('backend', 'model', 'effort', 'escalation_effort'),
    'audit': ('backend', 'model', 'effort'),
    'gemini': ('backend', 'model'),
    'research': ('model', 'effort'),
    'legacy_dual': ('model', 'effort'),
}
OPTIONAL_FIELDS = {
    'design_review': {'backend'},
    'coding': {'backend'},
    'audit': {'backend'},
    'gemini': {'backend', 'model'},
}
QUOTA_FIELDS = ('account_profile', 'limit_scope')
for stage in (*sorted(PLUGGABLE_STAGES), 'gemini'):
    FIELDS[stage] += QUOTA_FIELDS
    OPTIONAL_FIELDS[stage].update(QUOTA_FIELDS)
OPTIONS = {
    f'{stage}_{field}': (stage, field)
    for stage in ('design_review', 'coding', 'audit', 'gemini')
    for field in FIELDS[stage]
}
EFFORTS = {'minimal', 'low', 'medium', 'high', 'xhigh', 'max'}
GLM_DEFAULT_EFFORTS = {
    'design_review': {'effort': 'high'},
    'coding': {'effort': 'high', 'escalation_effort': 'high'},
    'audit': {'effort': 'max'},
}


def is_glm_route(route: dict | None) -> bool:
    if not isinstance(route, dict):
        return False
    model = str(route.get('model') or '').lower()
    return 'glm' in model


def backend_for(route: dict) -> str:
    return route.get('backend', 'codex_cli')


def gemini_backend_for(routes: dict | None) -> str:
    if not isinstance(routes, dict):
        return 'agy_cli'
    return (routes.get('gemini') or {}).get('backend', 'agy_cli')


def read_config(path):
    try:
        with Path(path).open(encoding='utf-8-sig') as stream:
            config = json.load(stream)
    except (ValueError, OSError):
        raise ValueError('无法读取模型路由配置 JSON') from None
    if not isinstance(config, dict) or config.keys() - FIELDS.keys():
        raise ValueError('模型路由配置含无效阶段')
    for stage, fields in config.items():
        if not isinstance(fields, dict) or fields.keys() - set(FIELDS[stage]):
            raise ValueError(f'模型路由配置 {stage} 含无效字段')
    return config


def load(overrides=None, *, environ=None, check_path=Path, legacy_model=None):
    """Overlay the selected JSON file, role environment variables and explicit options."""
    overrides = overrides or {}
    environ = os.environ if environ is None else environ
    routes = read_config(DEFAULT_CONFIG)
    if legacy_model is not None:
        routes['coding']['model'] = legacy_model
    path = overrides.get('model_config') or environ.get('V42_MODEL_CONFIG')
    explicit_fields: set[tuple[str, str]] = set()
    if path:
        for stage, values in read_config(check_path(path)).items():
            routes.setdefault(stage, {}).update(values)
            for field in values:
                explicit_fields.add((stage, field))
    for option, (stage, field) in OPTIONS.items():
        value = overrides.get(option)
        if value is None:
            value = environ.get(f'V42_{option.upper()}')
        if value is not None:
            routes.setdefault(stage, {})[field] = value
            explicit_fields.add((stage, field))
    # Programmatic GLM default effort rule: once GLM is selected for a stage,
    # design_review & coding default to high, and audit defaults to max (unless explicitly overridden).
    for stage, defaults in GLM_DEFAULT_EFFORTS.items():
        if is_glm_route(routes.get(stage)):
            for field, default_effort in defaults.items():
                if (stage, field) not in explicit_fields:
                    routes[stage][field] = default_effort
    for stage, fields in FIELDS.items():
        if stage in OPTIONAL_STAGES and stage not in routes:
            continue
        optional = OPTIONAL_FIELDS.get(stage, set())
        for field in fields:
            if field in optional and field not in routes.get(stage, {}):
                continue
            value = routes.get(stage, {}).get(field)
            if field == 'backend':
                allowed = GEMINI_BACKENDS if stage == 'gemini' else BACKENDS
                if stage == 'coding':
                    allowed = allowed | {'agy_cli'}
                valid = isinstance(value, str) and value in allowed
            elif field == 'model' or field in QUOTA_FIELDS:
                valid = isinstance(value, str) and bool(
                    re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*', value)
                )
            else:
                valid = isinstance(value, str) and value in EFFORTS
            if not valid:
                raise ValueError(f'模型路由配置 {stage}.{field} 无效')
    return routes


def add_cli_options(parser):
    parser.add_argument('--model-config', type=Path)
    for option in OPTIONS:
        flags = ['--' + option.replace('_', '-')]
        if option == 'coding_model':
            flags.insert(0, '--model')
        parser.add_argument(*flags, dest=option)


def cli_overrides(args):
    return {name: value for name in ('model_config', *OPTIONS)
            if (value := getattr(args, name, None)) is not None}
