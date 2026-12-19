"""Build small catalogue snapshots for publication and rollback tests."""
import hashlib
import json

from deploy.web.dep_overlay import empty_overlay
from deploy.web.graph import build_fact_graph_db
from ops.sqlite_3db import convert


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def both(text):
    return dict(en=text, zh=text)


def gap(slug, label):
    module = 'Conjectures.Example.' + label
    return dict(id=f'L-{slug}-{label.lower()}', module=module, file='lean/' + module.replace('.', '/') + '.lean',
                statement='True\n', role='target', track='one', plain_statement=both(label), depends_on=[])


def snapshot(folder, revision, main, problems):
    folder.mkdir(exist_ok=True)
    (folder / 'revision').write_text(revision)
    write(folder / 'history.json', [dict(sha=revision)])
    write(folder / 'gaps.json', main)
    write(folder / 'problems.json', problems)
    write(folder / 'verified-imports.json', {})
    (folder / 'proof-base-revision').write_text(hashlib.sha256(b'{}').hexdigest()[:16])
    write(folder / 'openings.json', {g['id']: 100 for doc in [main, *problems.values()] for g in doc['gaps']})
    overlay = empty_overlay(revision)
    write(folder / 'dependency-overlay.json', overlay)
    build_fact_graph_db(folder / convert.GRAPH, main, problems, {}, overlay=overlay)
