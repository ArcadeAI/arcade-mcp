import sys
from pathlib import Path

import pytest
from arcade_evals import EvalSuite

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
async def test_eval_suite_loads_later_stdio_tool_pages(tmp_path: Path) -> None:
    server = tmp_path / "paginated_server.py"
    server.write_text(
        """\
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    if request['method'] == 'initialize':
        result = {
            'protocolVersion': request['params']['protocolVersion'],
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'paged-tools', 'version': '1.0'},
        }
    elif request['method'] == 'tools/list':
        cursor = request.get('params', {}).get('cursor')
        name = 'read' if cursor is None else 'search'
        result = {'tools': [{'name': name, 'inputSchema': {'type': 'object'}}]}
        if cursor is None:
            result['nextCursor'] = 'second-page'
        else:
            assert cursor == 'second-page'
    else:
        continue
    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)
""",
        encoding="utf-8",
    )
    suite = EvalSuite(name="Tools", system_message="Choose the correct tool.")

    await suite.add_mcp_stdio_server([sys.executable, str(server)])

    assert suite.list_tool_names() == ["read", "search"]
