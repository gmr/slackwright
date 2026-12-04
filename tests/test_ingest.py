import base64
import unittest

import httpx

from slackwright import ingest
from tests import fake_slack

PNG = b'\x89PNG\r\n\x1a\nfake'


class FileServer:
    """An httpx transport that serves files and records requests."""

    def __init__(
        self,
        files: dict[str, tuple[int, str, bytes]],
        redirects: dict[str, str] | None = None,
    ) -> None:
        self.files = files
        self.redirects = redirects or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, mimetype, body = self.files.get(
            str(request.url), (404, 'text/plain', b'')
        )
        headers = {'content-type': mimetype}
        if location := self.redirects.get(str(request.url)):
            headers['location'] = location
        return httpx.Response(status, headers=headers, content=body)

    def client(self) -> httpx.AsyncClient:
        return ingest.http_client(
            'xoxb-test', transport=httpx.MockTransport(self)
        )


class IsSlackFileURLTestCase(unittest.TestCase):
    def test_urls(self) -> None:
        cases = {
            'https://files.slack.com/files-pri/T1-F1/a.png': True,
            'https://FILES.slack.com/a': True,
            'https://files.slack.com:443/a': True,
            'http://files.slack.com/a': False,
            'https://files.slack.com:8443/a': False,
            'https://files.slack.com.evil.example/a': False,
            'https://evil.example/files.slack.com': False,
            'https://user@files.slack.com/a': False,
            'https://evil.example\\@files.slack.com/a': False,
            'https://files.slack.com/a b': False,
            '': False,
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertIs(ingest.is_slack_file_url(url), expected)


class FileToBlockTestCase(unittest.TestCase):
    def test_types(self) -> None:
        self.assertEqual(
            ingest.file_to_block('application/pdf', b'%PDF')['type'],
            'document',
        )
        image = ingest.file_to_block('image/png; charset=x', PNG)
        self.assertEqual(image['source']['media_type'], 'image/png')
        self.assertEqual(base64.b64decode(image['source']['data']), PNG)
        self.assertEqual(
            ingest.file_to_block('application/json', b'{"a":1}'),
            {'type': 'text', 'text': '{"a":1}'},
        )
        self.assertEqual(
            ingest.file_to_block('application/octet-stream', b'plain'),
            {'type': 'text', 'text': 'plain'},
        )
        self.assertIn(
            'could not be decoded',
            ingest.file_to_block('application/octet-stream', b'\xff\xfe')[
                'text'
            ],
        )
        self.assertIn(
            'unsupported file type application/zip',
            ingest.file_to_block('application/zip', b'PK')['text'],
        )

    def test_image_over_limit(self) -> None:
        content = b'x' * (ingest.MAX_IMAGE_BYTES + 1)
        block = ingest.file_to_block('image/png', content)
        self.assertEqual(block['type'], 'text')
        self.assertIn('image is larger than the maximum', block['text'])


class DownloadTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_download(self) -> None:
        url = 'https://files.slack.com/a.png'
        server = FileServer({url: (200, 'image/png', PNG)})
        async with server.client() as client:
            block = await ingest.download(client, url)
        assert block is not None
        self.assertEqual(block['type'], 'image')
        self.assertEqual(
            server.requests[0].headers['authorization'], 'Bearer xoxb-test'
        )

    async def test_token_never_goes_to_other_hosts(self) -> None:
        server = FileServer({})
        async with server.client() as client:
            block = await ingest.download(client, 'https://evil.example/a')
        self.assertIsNone(block)
        self.assertEqual(server.requests, [])

    async def test_redirects_are_not_followed(self) -> None:
        url = 'https://files.slack.com/a'
        for target in ('https://evil.example/b', 'https://files.slack.com/b'):
            with self.subTest(target=target):
                server = FileServer(
                    {
                        url: (302, 'text/plain', b''),
                        target: (200, 'text/plain', b'x'),
                    },
                    redirects={url: target},
                )
                async with server.client() as client:
                    self.assertIsNone(await ingest.download(client, url))
                self.assertEqual(
                    [str(request.url) for request in server.requests], [url]
                )

    async def test_invalid_url(self) -> None:
        server = FileServer({})
        async with server.client() as client:
            self.assertIsNone(await ingest.download(client, 'https://[x/a'))
        self.assertEqual(server.requests, [])

    async def test_oversized_file(self) -> None:
        url = 'https://files.slack.com/big.txt'
        server = FileServer({url: (200, 'text/plain', b'x' * 2048)})
        async with server.client() as client:
            block = await ingest.download(client, url, max_bytes=1024)
        assert block is not None
        self.assertIn('larger than the maximum', block['text'])

    async def test_file_blocks_skips_failures(self) -> None:
        url = 'https://files.slack.com/a.txt'
        server = FileServer({url: (200, 'text/plain', b'hello')})
        files = [
            {'url_private': url},
            {'url_private_download': 'https://files.slack.com/missing'},
            {'name': 'no url'},
        ]
        async with server.client() as client:
            blocks = await ingest.file_blocks(client, files)
        self.assertEqual(blocks, [{'type': 'text', 'text': 'hello'}])

    async def test_file_blocks_uses_image_thumbnail(self) -> None:
        thumb = 'https://files.slack.com/a_720.png'
        server = FileServer(
            {
                thumb: (200, 'image/png', PNG),
                'https://files.slack.com/b.pdf': (
                    200,
                    'application/pdf',
                    b'%PDF',
                ),
            }
        )
        files = [
            {
                'mimetype': 'image/png',
                'thumb_720': thumb,
                'url_private': 'https://files.slack.com/a.png',
            },
            {
                'mimetype': 'application/pdf',
                'thumb_720': 'https://files.slack.com/b_720.png',
                'url_private': 'https://files.slack.com/b.pdf',
            },
        ]
        async with server.client() as client:
            blocks = await ingest.file_blocks(client, files)
        self.assertEqual(
            [block['type'] for block in blocks], ['image', 'document']
        )
        self.assertEqual(
            [str(request.url) for request in server.requests],
            [thumb, 'https://files.slack.com/b.pdf'],
        )

    async def test_file_blocks_external_file(self) -> None:
        server = FileServer({})
        files = [
            {
                'is_external': True,
                'external_type': 'gdrive',
                'title': 'Plan',
                'url_private': 'https://docs.google.com/document/d/1',
            },
            {'is_external': True, 'url_private': 'https://evil.example/a'},
        ]
        async with server.client() as client:
            blocks = await ingest.file_blocks(client, files)
        self.assertEqual(server.requests, [])
        self.assertIn(
            'The file "Plan" is stored outside Slack (gdrive)',
            blocks[0]['text'],
        )
        self.assertIn(
            'The file "attached file" is stored outside Slack, so',
            blocks[1]['text'],
        )


class MessageTextTestCase(unittest.TestCase):
    def test_blocks(self) -> None:
        message = {
            'text': 'New report',
            'blocks': [
                {
                    'type': 'rich_text',
                    'elements': [{'type': 'text', 'text': 'ignored'}],
                },
                {
                    'type': 'section',
                    'text': {'type': 'mrkdwn', 'text': '*Summary*'},
                    'fields': [{'type': 'plain_text', 'text': 'P1'}],
                    'accessory': {
                        'type': 'button',
                        'text': {'type': 'plain_text', 'text': 'Open'},
                    },
                },
                {
                    'type': 'actions',
                    'elements': [
                        {
                            'type': 'button',
                            'text': {'type': 'plain_text', 'text': 'Ack'},
                        }
                    ],
                },
            ],
        }
        self.assertEqual(
            ingest.message_text(message), 'New report\n\n*Summary*\nP1'
        )

    def test_attachments(self) -> None:
        message = {
            'attachments': [
                {
                    'fallback': 'unused',
                    'pretext': 'Pre',
                    'title': 'Report',
                    'text': 'Full body',
                    'fields': [
                        {'title': 'Customer', 'value': 'Acme'},
                        {'value': 'no title'},
                    ],
                },
                {
                    'fallback': 'Unfurled link',
                    'from_url': 'https://example.com/a',
                },
            ]
        }
        self.assertEqual(
            ingest.message_text(message),
            'Pre\nReport\nFull body\nCustomer: Acme\nno title\n\n'
            '[Link preview of https://example.com/a, not written by the '
            'author]\nUnfurled link',
        )

    def test_repeated_parts_are_left_out(self) -> None:
        message = {
            'text': 'Deploy done for api',
            'blocks': [
                {
                    'type': 'section',
                    'text': {'type': 'mrkdwn', 'text': 'Deploy done'},
                }
            ],
            'attachments': [{'fallback': 'for api'}],
        }
        self.assertEqual(ingest.message_text(message), 'Deploy done for api')

    def test_repeated_parts_are_left_out_new_parts_kept(self) -> None:
        message = {
            'text': 'Summary',
            'blocks': [
                {
                    'type': 'section',
                    'text': {'type': 'mrkdwn', 'text': 'Summary'},
                },
                {
                    'type': 'section',
                    'text': {'type': 'mrkdwn', 'text': 'Details'},
                },
            ],
            'attachments': [
                {'fallback': 'unused', 'title': 'Summary', 'text': 'Body'}
            ],
        }
        self.assertEqual(
            ingest.message_text(message), 'Summary\n\nDetails\n\nBody'
        )


class ThreadTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_thread(self) -> None:
        image_url = 'https://files.slack.com/chart.png'
        server = FileServer({image_url: (200, 'image/png', PNG)})
        async with fake_slack.FakeSlack() as slack:
            users = {
                'UBOT': {'name': 'aj'},
                'U1': {'profile': {'display_name': 'ann'}},
                'U2': {'real_name': 'Bob B'},
            }
            slack.responses['users.info'] = lambda payload: {
                'ok': True,
                'user': users[payload['user']],
            }
            slack.responses['conversations.replies'] = [
                {
                    'ok': True,
                    'messages': [
                        {'user': 'UBOT', 'text': 'hello', 'ts': '1'},
                        {'user': 'U1', 'text': 'hi <@UBOT>', 'ts': '2'},
                        {
                            'user': 'U2',
                            'text': 'see <@U1|ann>',
                            'ts': '3',
                            'files': [{'url_private': image_url}],
                        },
                    ],
                    'response_metadata': {'next_cursor': 'next'},
                },
                {
                    'ok': True,
                    'messages': [
                        {'subtype': 'channel_join', 'user': 'U3'},
                        {
                            'user': 'UBOT',
                            'text': 'here',
                            'ts': '4',
                            'files': [{'name': 'report.csv'}],
                        },
                        {'user': 'U1', 'text': '', 'ts': '5'},
                    ],
                },
            ]
            async with server.client() as client:
                messages = await ingest.thread(
                    slack.client, client, 'C1', '1', 'UBOT'
                )
        pages = slack.payloads('conversations.replies')
        self.assertNotIn('cursor', pages[0])
        self.assertEqual(pages[1]['cursor'], 'next')
        self.assertEqual(len(slack.payloads('users.info')), 3)
        self.assertEqual(len(messages), 2)
        user, assistant = messages
        self.assertEqual(user['role'], 'user')
        self.assertEqual(
            [part['type'] for part in user['content']],
            ['text', 'text', 'text', 'image'],
        )
        # The thread starts with the bot, so its post stays as context.
        self.assertEqual(
            user['content'][0]['text'], '<bot:aj UBOT> [ts=1] hello'
        )
        self.assertEqual(user['content'][1]['text'], '<@ann> [ts=2] hi @aj')
        self.assertEqual(
            user['content'][2]['text'], '<@Bob B> [ts=3] see @ann'
        )
        self.assertEqual(
            assistant,
            {'role': 'assistant', 'content': 'here\n\n[Attached: report.csv]'},
        )

    async def _thread(
        self, replies: list[dict[str, str]], max_messages: int
    ) -> tuple[list[ingest.Message], fake_slack.FakeSlack]:
        async with fake_slack.FakeSlack() as slack:
            slack.responses['users.info'] = {'ok': True, 'user': {}}
            slack.responses['conversations.replies'] = {
                'ok': True,
                'messages': replies,
            }
            async with FileServer({}).client() as client:
                messages = await ingest.thread(
                    slack.client, client, 'C1', '1', 'UBOT', max_messages
                )
        return messages, slack

    async def test_max_messages(self) -> None:
        replies = [
            {'user': 'U1', 'text': 'one', 'ts': '1'},
            {'user': 'UBOT', 'text': 'two', 'ts': '2'},
            {'user': 'U1', 'text': 'three', 'ts': '3'},
            {'user': 'UBOT', 'text': 'four', 'ts': '4'},
        ]
        expected = [
            {'role': 'user', 'content': '<@U1> [ts=3] three'},
            {'role': 'assistant', 'content': 'four'},
        ]
        messages, _ = await self._thread(replies, 2)
        self.assertEqual(messages, expected)
        # The window starts with a bot post. It stays, in the user turn.
        messages, _ = await self._thread(replies, 3)
        self.assertEqual(
            messages[0]['content'],
            '<bot:UBOT UBOT> [ts=2] two\n\n<@U1> [ts=3] three',
        )
        self.assertEqual(messages[1:], expected[1:])
        messages, slack = await self._thread(replies, 0)
        self.assertEqual(messages, [])
        self.assertEqual(slack.calls, [])

    async def test_leading_bot_posts_and_app_users(self) -> None:
        replies = [
            {
                'user': 'UBOT',
                'bot_id': 'BBOT',
                'bot_profile': {'name': 'aj'},
                'text': 'Daily report',
                'ts': '1',
            },
            {
                'user': 'UAPP',
                'bot_id': 'BAPP',
                'bot_profile': {'name': 'Front'},
                'text': 'New ticket',
                'ts': '2',
            },
            {'user': 'UBOT', 'text': 'answer', 'ts': '3'},
        ]
        messages, _ = await self._thread(replies, 50)
        self.assertEqual(
            messages,
            [
                {
                    'role': 'user',
                    'content': (
                        '<bot:aj UBOT> [ts=1] Daily report\n\n'
                        '<bot:Front UAPP> [ts=2] New ticket'
                    ),
                },
                {'role': 'assistant', 'content': 'answer'},
            ],
        )

    async def test_thread_broadcast_is_kept(self) -> None:
        replies = [
            {'user': 'U1', 'text': 'hi', 'ts': '1'},
            {
                'user': 'U1',
                'text': 'also',
                'ts': '2',
                'subtype': 'thread_broadcast',
            },
        ]
        messages, _ = await self._thread(replies, 50)
        self.assertEqual(
            messages[0]['content'],
            '<@U1> [ts=1] hi\n\n<@U1> [ts=2] also',
        )

    async def test_bot_message_is_kept(self) -> None:
        replies = [
            {
                'subtype': 'bot_message',
                'bot_id': 'B1',
                'bot_profile': {'name': 'Front'},
                'text': 'report',
                'ts': '1',
                'attachments': [{'pretext': 'From <@U1>'}],
            },
            {
                'subtype': 'bot_message',
                'bot_id': 'B2',
                'username': '<@Gavin>\n[evil]',
                'text': 'x',
                'ts': '2',
            },
            {'subtype': 'bot_message', 'text': 'no author', 'ts': '3'},
        ]
        messages, slack = await self._thread(replies, 50)
        self.assertEqual(
            messages[0]['content'],
            '<bot:Front B1> [ts=1] report\n\nFrom @U1\n\n'
            '<bot:Gavinevil B2> [ts=2] x',
        )
        # The mention in the attachment is fetched before the loop.
        self.assertEqual(
            [p['user'] for p in slack.payloads('users.info')], ['U1']
        )

    async def test_own_blocks_are_not_repeated(self) -> None:
        replies = [
            {'user': 'U1', 'text': 'hi', 'ts': '1'},
            {
                'user': 'UBOT',
                'text': 'answer',
                'ts': '2',
                'blocks': [
                    {
                        'type': 'section',
                        'text': {'type': 'mrkdwn', 'text': 'answer'},
                    }
                ],
            },
        ]
        messages, _ = await self._thread(replies, 50)
        self.assertEqual(
            messages[1], {'role': 'assistant', 'content': 'answer'}
        )

    async def test_file_share_is_kept(self) -> None:
        replies = [
            {'user': 'U1', 'text': 'hi', 'ts': '1'},
            {
                'user': 'U1',
                'text': 'see this',
                'ts': '2',
                'subtype': 'file_share',
            },
        ]
        messages, _ = await self._thread(replies, 50)
        self.assertEqual(
            messages[0]['content'],
            '<@U1> [ts=1] hi\n\n<@U1> [ts=2] see this',
        )


class ToMessagesTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_name_of_and_max_bytes(self) -> None:
        url = 'https://files.slack.com/a.txt'
        server = FileServer({url: (200, 'text/plain', b'x' * 2048)})
        asked: list[str] = []

        async def name_of(user_id: str) -> str:
            asked.append(user_id)
            return {'U1': 'ann', 'U2': 'bob'}[user_id]

        messages = [
            {
                'user': 'U1',
                'text': 'hi <@U2>',
                'ts': '1',
                'files': [{'url_private': url}],
            }
        ]
        async with fake_slack.FakeSlack() as slack:
            async with server.client() as client:
                result = await ingest.to_messages(
                    slack.client,
                    client,
                    messages,
                    'UBOT',
                    name_of=name_of,
                    max_bytes=1024,
                )
        self.assertEqual(slack.calls, [])
        self.assertEqual(sorted(asked), ['U1', 'U2'])
        content = result[0]['content']
        self.assertTrue(content.startswith('<@ann> [ts=1] hi @bob\n\n'))
        self.assertIn('larger than the maximum of 1,024 bytes', content)

    async def test_name_of_raises(self) -> None:
        async def name_of(user_id: str) -> str:
            if user_id == 'U2':
                raise KeyError(user_id)
            return 'ann'

        messages = [{'user': 'U1', 'text': 'hi <@U2>', 'ts': '1'}]
        async with fake_slack.FakeSlack() as slack:
            async with httpx.AsyncClient() as client:
                result = await ingest.to_messages(
                    slack.client, client, messages, 'UBOT', name_of=name_of
                )
        self.assertEqual(result[0]['content'], '<@ann> [ts=1] hi @U2')
