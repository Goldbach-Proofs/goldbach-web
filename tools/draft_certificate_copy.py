"""Print a certificate copy draft to stdout for human review, not runtime use.

Provide UTF-8 JSON on stdin with task_id (local output key), statement, and context.
Use only public mathematical text in statement and context; omit names, handles,
contact details, and other contributor or reviewer identifiers from both fields.
密钥从本地环境变量 MINIMAX_MPLAN_API_KEY 读取。
"""

import json
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.web import certificate_copy

MAX_INPUT_BYTES = 128 * 1024


def read_task():
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError
    task = certificate_copy.load_json(raw.decode('utf-8'))
    if not isinstance(task, dict):
        raise ValueError
    values = [task.get(field) for field in ('task_id', 'statement', 'context')]
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError
    for value in values:
        value.encode('utf-8')
    return values


def main():
    try:
        task_id, statement, context = read_task()
    except (ValueError, OSError, RecursionError):
        print('Expected UTF-8 JSON on stdin with nonempty task_id, statement, and context strings.',
              file=sys.stderr)
        return 1
    try:
        draft = certificate_copy._generate_copy(statement, context, task_id=task_id)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps({task_id: draft}, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.exit(main())
