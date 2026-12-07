#!/usr/bin/env python3
"""Verify a fresh native Codex QA transcript and its fixture screenshots."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from acceptance import check, png


SERVER = 'pandora-browser'
MARKERS = ('Order confirmed for Native Desk', 'Order confirmed for Native Mobile',
           'Fixture delivery estimate failed', '/api/delivery-estimate')


def verify(events, desktop, mobile):
    thread = None
    completed = False
    calls = []
    with events.open(encoding='utf-8') as stream:
        for line in stream:
            event = json.loads(line)
            if event['type'] == 'thread.started':
                check(thread is None, 'Expected exactly one fresh Codex thread')
                thread = event['thread_id']
            if event['type'] == 'turn.completed':
                completed = True
            item = event.get('item', {})
            if event['type'] == 'item.completed' and item.get('type') == 'mcp_tool_call' and item.get('server') == SERVER:
                check(thread, 'MCP action preceded thread start')
                check(item.get('status') == 'completed' and not item.get('error'), f'{item["tool"]} did not complete successfully')
                calls.append(item)
    check(thread and completed, 'The native Codex event stream is incomplete')
    names = [item['tool'] for item in calls]
    for name in ('browser_navigate', 'browser_snapshot', 'browser_click', 'browser_resize', 'browser_console_messages',
                 'browser_network_requests', 'browser_take_screenshot', 'browser_close'):
        check(name in names, f'Expected a native {SERVER}/{name} tool call')
    check('browser_type' in names or 'browser_fill_form' in names, 'Expected form input via native MCP')
    check(names[-1] == 'browser_close', 'Expected native browser_close after the final fixture action')
    navigation = [urlsplit(item['arguments']['url']) for item in calls if item['tool'] == 'browser_navigate']
    check(navigation and all(url.scheme == 'http' and url.hostname == '127.0.0.1' for url in navigation),
          'All native navigation must stay inside the loopback fixture')
    check(any(url.path == '/checkout' for url in navigation), 'Expected the fixture checkout URL')
    sizes = {(item['arguments'].get('width'), item['arguments'].get('height'))
             for item in calls if item['tool'] == 'browser_resize'}
    check({(1280, 800), (390, 844)} <= sizes, 'Expected native desktop and mobile viewport calls')
    files = {Path(item['arguments'].get('filename', '')).name
             for item in calls if item['tool'] == 'browser_take_screenshot'}
    check({desktop.name, mobile.name} <= files, 'Expected native MCP calls to write both named screenshots')
    tool_text = '\n'.join(block['text'] for item in calls for block in (item.get('result') or {}).get('content', [])
                          if block.get('type') == 'text')
    for marker in MARKERS:
        check(marker in tool_text, f'Expected {marker!r} in actual native MCP output')
    check(any('/api/delivery-estimate' in line and '503' in line for line in tool_text.splitlines()),
          'Expected the fixture 503 in actual native MCP output')
    return {'format': 'pandora-browser/native-acceptance-v1', 'thread': thread, 'server': SERVER,
            'tool_call_count': len(calls), 'closed': True,
            'screenshots': [png(desktop, 1280, 800), png(mobile, 390, 844)]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('events', type=Path)
    parser.add_argument('desktop', type=Path)
    parser.add_argument('mobile', type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.events, args.desktop, args.mobile), indent=2))


if __name__ == '__main__':
    main()
