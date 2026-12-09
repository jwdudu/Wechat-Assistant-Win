import base64
import contextlib
import io
import json
from pathlib import Path
from sqlcipher3 import dbapi2 as sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import wave
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import zstandard


sys.stdout.reconfigure(encoding='utf-8')
import wechat_chat_assistant as app

results = []


def check(name, fn):
    try:
        detail = fn()
    except Exception as exc:
        results.append((name, 'FAIL', f'{type(exc).__name__}: {exc}'))
    else:
        results.append((name, 'PASS', detail or ''))


def cli(*argv, expect=0):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        args = app.build_parser().parse_args(['--config', str(config), *map(str, argv)])
        try:
            args.func(args)
        except SystemExit as exc:
            code = exc.code
        else:
            code = 0
    assert code == expect, (argv, code, out.getvalue(), err.getvalue())
    return out.getvalue(), err.getvalue()


def db(name, ddl, entries=()):
    path = app.db_path(account, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f'PRAGMA key="{fixture_key}"')
        connection.executescript(ddl)
        for statement, rows in entries:
            connection.executemany(statement, rows)
    return path


def init_config():
    cli('--keys-file', keyfile, '--account-dir', account, 'init')
    assert set(app.load_config(config)['keys']) == set(keys)
    original = app.load_config(config)
    original['test_marker'] = True
    app.write_private_json(config, original)
    cli('--keys-file', keyfile, '--account-dir', account, 'init', '--merge')
    assert app.load_config(config)['test_marker'] is True


def doctor():
    with patch.object(app, 'data_roots', return_value=[account.parent.parent]):
        out, _ = cli('doctor')
    assert 'detected_accounts: 1' in out and 'config_status: present' in out
    assert str(account) not in out and fixture_key.encode() not in config.read_bytes()


def verify():
    result = json.loads(cli('verify')[0])
    assert result['verified'] and len(result['checks']) == 5
    with patch.object(app, 'run_sql', return_value=[]):
        assert not json.loads(cli('verify', expect=1)[0])['verified']


def sessions():
    rows = json.loads(cli('--json', 'sessions')[0])
    assert [r['username'] for r in rows] == ['room@chatroom', 'wxid_one', 'wxid_two']
    _, err = cli('read', '--user', '同名', expect=2)
    assert 'Multiple sessions matched' in err


def read_group():
    args = ('--user', 'room@chatroom', '--limit', 3)
    msgs = json.loads(cli('--json', 'read', *args)[0])['messages']
    assert [m['local_id'] for m in msgs] == [3, 2, 1]
    assert [m['sender'] for m in msgs] == ['', '同名', '我']
    assert msgs[1]['text'] == '压缩消息 OK'
    old = json.loads(cli('--json', 'messages', *args, '--limit', 2, '--oldest-first')[0])['messages']
    assert [m['local_id'] for m in old] == [2, 3]


def read_private():
    msgs = json.loads(cli('--json', 'read', '--user', 'wxid_one')[0])['messages']
    assert len(msgs) == 1 and msgs[0]['sender'] == '同名' and msgs[0]['text'] == '私聊消息'


def exports():
    json_path, text_path = tmp / '输出 JSON.json', tmp / '输出文本.txt'
    cli('--json', 'export', '--user', 'room@chatroom', '--output', json_path)
    cli('export', '--user', 'room@chatroom', '--output', text_path)
    assert [m['local_id'] for m in json.loads(json_path.read_text(encoding='utf8'))['messages']] == [1, 2, 3]
    assert '压缩消息 OK' in text_path.read_text(encoding='utf8')
    folder = tmp / '窗口导出'
    bubble = {'kind': 'text', 'sender': '我', 'text': '相同内容\n第二行'}
    app.export_window('测试群', [bubble, bubble], folder)
    saved = json.loads((folder / 'messages.json').read_text(encoding='utf8'))
    assert saved['session']['source'] == 'wechat_window'
    assert saved['messages'] == [dict(bubble, time=None, local_id=None, server_id=None)] * 2
    assert ('时间未知\n1. 时间未知  我  相同内容\n   第二行\n2. 时间未知  我  相同内容\n   第二行\n'
            in (folder / 'messages.txt').read_text(encoding='utf8'))
    try:
        app.export_window('另一会话', [], folder)
    except FileExistsError:
        pass
    else:
        raise AssertionError('existing window export was replaced')


def decode_failures():
    args = ('--user', 'wxid_two')
    message = json.loads(cli('--json', 'read', *args)[0])['messages'][0]
    assert message['local_id'] == 6 and message['sender'] == '同名'
    assert message['detail']['decode_error'] == '正文无法解码'
    assert message['text'] == '[正文无法解码]'
    for flags, suffix in [((), 'txt'), (('--json',), 'json')]:
        path = tmp / f'损坏正文.{suffix}'
        cli(*flags, 'export', *args, '--output', path)
        assert '[正文无法解码]' in path.read_text(encoding='utf8')
    row = {'local_type': 3, 'message_content_hex': 'ff', '_fts_text': '图片摘要'}
    image = app.decode_message(row, 'wxid_two', {})
    assert image['kind'] == 'image' and '[图片]' in image['text']
    assert '[全文索引文本] 图片摘要' in image['text'] and image['detail']['source'] == 'fts'
    row = {'local_type': 1, 'message_content_hex': 'ff', 'compress_content_hex': '4142'}
    assert '[备用字段文本] AB' in app.decode_message(row, 'wxid_two', {})['text']
    assert 'decode_error' not in decode(3, '')['detail']


def fts():
    locked = db('message_2.db', 'CREATE TABLE test_only(id);')
    try:
        out, err = cli('--json', 'read', '--user', 'room@chatroom')
        msgs = json.loads(out)['messages']
        assert msgs[0]['detail']['source'] == 'fts' and msgs[0]['text'] == '缓存索引文本'
        assert 'text only' in err
    finally:
        locked.unlink()


def one_shard_layout():
    config_data = app.load_config(config)
    one_shard = {name: value for name, value in config_data['keys'].items() if name != 'message_1.db'}
    path = app.db_path(account, 'message_1.db')
    parked = path.with_suffix('.parked')
    path.rename(parked)
    try:
        app.write_private_json(config, {**config_data, 'keys': one_shard})
        result = json.loads(cli('verify')[0])
        assert result['verified'] and all(c['database'] != 'message_1.db' for c in result['checks'])
        actual = json.loads(cli('--json', 'read', '--user', 'room@chatroom')[0])['messages']
        assert [m['local_id'] for m in actual] == [3, 1]
    finally:
        parked.rename(path)
        app.write_private_json(config, config_data)


def protection_checks():
    test_db = app.load_db(account, keys, 'contact.db')
    assert not test_db.path.read_bytes().startswith(b'SQLite format 3')
    try:
        app.run_sql(test_db, 'DELETE FROM contact')
    except RuntimeError:
        pass
    else:
        raise AssertionError('write unexpectedly succeeded')
    assert len(app.run_sql(test_db, 'SELECT * FROM contact')) == 4
    bad_key = 'ff' * 32
    bad_file = tmp / 'wrong.key'
    bad_file.write_text('session.db = '+bad_key, encoding='utf8')
    saved_config = config.read_bytes()
    cli('--keys-file', bad_file, '--account-dir', account, 'init', '--merge', expect='凭据验证失败: session.db。已有配置已保留。')
    assert config.read_bytes() == saved_config


def decode(kind, body):
    return app.decode_message({'local_type': kind, 'create_time': now,
                               'message_content_hex': body.encode().hex()}, 'wxid_one', {})


def message_types():
    basic = {'image': (3, '<msg/>'), 'video': (43, '<msg><videomsg playlength="4"/></msg>'),
             'voice': (34, '<msg><voicemsg voicelength="2000"/></msg>'), 'emoji': (47, '<msg/>'),
             'location': (48, '<msg><location poiname="测试地点"/></msg>'),
             'contact_card': (42, '<msg nickname="测试名片"/>'), 'call': (50, '<msg/>'),
             'system': (10000, '模拟系统消息')}
    inner = '<recordinfo><datalist><dataitem datatype="1"><datadesc>转发内文</datadesc></dataitem></datalist></recordinfo>'
    record = f'<recordinfo><datalist><dataitem datatype="17"><recordxml>{inner}</recordxml></dataitem></datalist></recordinfo>'
    application = {'music': (3, ''), 'link': (5, '<url>https://example.com</url>'),
                   'file': (6, '<appattach><totallen>4</totallen></appattach>'),
                   'forward': (19, f'<recorditem><![CDATA[{record}]]></recorditem>'),
                   'channel_video': (51, '<finderFeed><desc>测试视频</desc></finderFeed>'),
                   'quote': (57, '<refermsg><type>1</type><content>被引用原话</content></refermsg>'),
                   'mini_program': (33, ''), 'pat': (62, ''), 'transfer': (2000, ''),
                   'red_packet': (2001, ''), 'announcement': (87, '')}
    outputs = {expected: decode(*args) for expected, args in basic.items()}
    for expected, (number, details) in application.items():
        outputs[expected] = decode(49, f'<msg><appmsg><type>{number}</type><title>样例</title>{details}</appmsg></msg>')
    assert {name: msg['kind'] for name, msg in outputs.items()} == {name: name for name in outputs}
    assert outputs['quote']['detail']['quote']['text'] == '被引用原话'
    assert outputs['forward']['detail']['items'][0]['items'][0]['text'] == '转发内文'
    return f'{len(outputs)} message kinds'


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def media_paths():
    index = app.MediaIndex(account, 'room@chatroom')
    month = '2026-01'
    image = write(index.msg_root / 'attach' / index.session_hash / month / 'Img' / 'synthetic_h.dat', b'test')
    video = write(index.msg_root / 'video' / month / 'synthetic.mp4', b'\0\0\0\x18ftypmp42')
    write(index.msg_root / 'file' / month / '演示.txt', b'wrong length')
    attachment = write(index.msg_root / 'file' / month / '演示(1).txt', b'test')
    nested = write(index.msg_root / 'attach' / index.session_hash / month / 'Rec' / 'synthetic' / 'F' / '0_1' / '演示.txt', b'test')
    assert Path(index.image(month, 'synthetic')[0]['path']) == image
    assert Path(index.video(month, 'synthetic')[0]['path']) == video
    assert Path(index.file(month, '演示.txt', 4)[0]['path']) == attachment
    assert Path(index.record(month, 'synthetic', [0, 1])[0]['path']) == nested


def image_copy():
    index = app.MediaIndex(account, 'room@chatroom')
    png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a1iQAAAAASUVORK5CYII=')
    # Feed an independently generated test payload with a fixed, invented key.
    key, tail_key = b'1234567890123456', 42
    encoder = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    payload = encoder.update(png[:16] + bytes([16]) * 16) + encoder.finalize()
    payload += png[16:-8] + bytes(byte ^ tail_key for byte in png[-8:])
    image_hash = '0123456789abcdef' * 2
    month = app.message_month({'create_time': now + 9})
    fixture = write(index.msg_root / 'attach' / index.session_hash / month / 'Img' / f'{image_hash}.dat',
                    app.V2_IMAGE_MAGIC + b'\0\0' + struct.pack('<II', 16, 8) + b'\0' + payload)
    data = app.load_config(config)
    data['image_key'] = {'aes_key': key.hex(), 'xor_key': tail_key}
    app.write_private_json(config, data)
    result = json.loads(cli('--json', 'decrypt-image', fixture, '--out-dir', tmp / 'images')[0])[0]
    assert Path(result['decrypted_path']).read_bytes() == png
    assert json.loads(cli('image-key')[0])['xor_trailer_check'] == '1/1'
    db('message_0.db', '', [(f'INSERT INTO {group} VALUES (?,?,?,?,?,?,?,?,?,?)',
                            [(9, 309, 3, 9, now + 9, 1, None, '<msg/>', None, image_hash.encode())])])
    try:
        path = tmp / 'with image.json'
        cli('--json', 'export', '--user', 'room@chatroom', '--output', path, '--decrypt-images')
        image = json.loads(path.read_text(encoding='utf8'))['messages'][-1]
        assert Path(image['detail']['attachments'][0]['decrypted_path']).read_bytes() == png
    finally:
        db('message_0.db', f'DELETE FROM {group} WHERE local_id=9;')


def wxgf_conversion():
    hevc = subprocess.run(
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=size=64x64:rate=1:color=blue',
         '-frames:v', '1', '-c:v', 'libx265', '-x265-params', 'pools=1:frame-threads=1', '-f', 'hevc', '-'],
        capture_output=True, check=True, timeout=12,
    ).stdout
    jpeg = app.wxgf_to_jpg(b'wxgf' + hevc)
    assert jpeg.startswith(b'\xff\xd8\xff') and jpeg.endswith(b'\xff\xd9')


def voice_mock():
    voices = [{'kind': 'voice', 'server_id': 304, 'text': '语音'}]
    cache = tmp / 'voice_cache.json'
    media_db = app.load_db(account, keys, 'media_0.db')
    transcriber = app.VoiceTranscriber([media_db], 'room@chatroom', cache, 'http://127.0.0.1:1/speech-to-text')
    with patch.object(transcriber, 'check'), patch.object(app, 'silk_to_wav', return_value=b'RIFF') as convert, \
         patch.object(app, 'post_multipart', return_value={'status': 'success', 'text': '模拟转写'}):
        assert transcriber.apply(voices) == (1, 0)
        convert.assert_called_once_with(b'fake SILK')
    assert voices[0]['detail']['transcript'] == '模拟转写'
    second = app.VoiceTranscriber([media_db], 'room@chatroom', cache, transcriber.asr_url)
    with patch.object(second, 'check', side_effect=AssertionError('cache missed')):
        assert second.apply(voices) == (1, 0)


def voice_codec():
    import pilk

    pcm = write(tmp / 'source.pcm', struct.pack('<4h', 0, 2000, 0, -2000) * 2000)
    silk = tmp / 'voice.silk'
    pilk.encode(str(pcm), str(silk), pcm_rate=16000, tencent=True)
    with wave.open(io.BytesIO(app.silk_to_wav(silk.read_bytes()))) as wav:
        assert wav.getframerate() == 16000 and wav.getnchannels() == 1
        assert wav.getnframes() >= 6400 and any(wav.readframes(wav.getnframes()))


def fts_session_isolation():
    index = app.load_db(account, keys, 'message_fts.db')
    db('message_fts.db', '', [('INSERT INTO message_fts_v4_0 VALUES (?,?,?,?,?,?,?)',
                              [('其他会话的内容', 1, 1, 1, 2, now + 1, 2)])])
    rows = [{'local_id': 1, 'create_time': now + 1}]
    app.attach_fts_text(rows, index, 'room@chatroom')
    assert '_fts_text' not in rows[0]
    app.attach_fts_text(rows, index, 'wxid_one')
    assert rows[0]['_fts_text'] == '其他会话的内容'


def voice_unavailable():
    with patch.dict(sys.modules, {'pilk': None}):
        try:
            app.silk_to_wav(b'#!SILK_V3')
        except RuntimeError as exc:
            assert 'pilk' in str(exc)
        else:
            raise AssertionError('missing dependency should be reported')
    with patch.object(app.VoiceTranscriber, 'check', side_effect=RuntimeError('simulation unavailable')):
        # Add a synthetic voice row to exercise command_messages' fallback.
        db('message_0.db', '', [(f'INSERT INTO {group} VALUES (?,?,?,?,?,?,?,?,?,?)',
                                [(8, 304, 34, 8, now + 8, 1, None, '<msg/>', None, None)])])
        try:
            out, err = cli('--json', 'read', '--user', 'room@chatroom', '--transcribe-voice')
            assert 'Voice: skipped, simulation unavailable' in err
            assert json.loads(out)['messages'][0]['kind'] == 'voice'
        finally:
            db('message_0.db', f'DELETE FROM {group} WHERE local_id=8;')


def articles_mock():
    def response(html):
        handle = io.BytesIO(html.encode())
        handle.geturl = lambda: 'https://mp.weixin.qq.com/s/synthetic'
        return handle

    html = '<meta property="og:title" content="模拟文章"><div id="js_content"><p>模拟正文</p></div><script>'
    out = tmp / 'articles'
    def link(suffix):
        return {'kind': 'link', 'text': '链接', 'detail': {'url': f'https://mp.weixin.qq.com/s/{suffix}'}}

    messages = [link('ok'), link('deleted')]
    with patch.object(app.urllib.request, 'urlopen', side_effect=[response(html), response('已被发布者删除')]), \
         patch.object(app.time, 'sleep'):
        assert app.fetch_message_articles(messages, out) == (1, 1)
    assert '模拟正文' in next(out.glob('*.md')).read_text(encoding='utf8')
    assert messages[1]['detail']['article']['status'] == 'deleted'
    with patch.object(app.urllib.request, 'urlopen', side_effect=AssertionError('cache missed')):
        cached = link('ok')
        assert app.fetch_message_articles([cached], out) == (1, 0)
        assert cached['detail']['article'] == messages[0]['detail']['article']
        Path(cached['detail']['article']['path']).write_text('# 只有标题', encoding='utf8')
        assert app.fetch_message_articles([link('ok')], out) == (0, 1)


def windows_encoding():
    result = subprocess.run([sys.executable, str(Path(app.__file__)), '--config', str(config),
                             '--json', 'read', '--user', '测试群'], capture_output=True, check=True)
    msgs = json.loads(result.stdout.decode('utf-8'))['messages']
    assert msgs[1]['text'] == '压缩消息 OK'


with tempfile.TemporaryDirectory(prefix='wechat-parity-', dir=Path(__file__).parent) as path:
    tmp = Path(path)
    account = tmp / '虚构账号' / 'db_storage'
    config = tmp / 'config' / 'fixture.json'
    keyfile = tmp / 'synthetic.txt'
    now = 1767225600
    fixture_key = "x'" + ('aa' * 32) + "'"
    keys = dict.fromkeys((*app.REQUIRED_DBS, 'message_1.db', 'message_fts.db', 'media_0.db'), fixture_key)
    keyfile.write_text(''.join(f'{key} = {value}\n' for key, value in keys.items()), encoding='utf8')
    db('session.db', 'CREATE TABLE SessionTable (username,summary,last_timestamp,sort_timestamp,last_msg_type,last_msg_sub_type,last_msg_sender,last_sender_display_name,unread_count,is_hidden);', [
        ('INSERT INTO SessionTable VALUES (?,?,?,?,1,0,"","",0,0)', [(name, '摘要', now + i, now + i) for i, name in enumerate(('wxid_two', 'wxid_one', 'room@chatroom'))]),
    ])
    db('contact.db', 'CREATE TABLE contact(username,nick_name,remark);', [
        ('INSERT INTO contact VALUES (?,?,?)', [('wxid_one','同名',''), ('wxid_two','同名',''), ('room@chatroom','测试群',''), ('wxid_me','我','')]),
    ])
    names = 'CREATE TABLE Name2Id(user_name); INSERT INTO Name2Id VALUES ("wxid_one"),("wxid_me");'
    group, one, two = [app.msg_table_name(x) for x in ('room@chatroom','wxid_one','wxid_two')]
    schema = '(local_id,server_id,local_type,sort_seq,create_time,real_sender_id,source,message_content,compress_content,packed_info_data);'
    def row(id_, sender, body):
        return (id_, 300 + id_, 1, id_, now + id_, sender, None, body, None, None)
    db('message_0.db', names + ''.join(f'CREATE TABLE {name}{schema}' for name in (group, one, two)), [
        (f'INSERT INTO {group} VALUES (?,?,?,?,?,?,?,?,?,?)', [row(1, 2, '第一条'), row(3, 0, '暂无署名')]),
        (f'INSERT INTO {one} VALUES (?,?,?,?,?,?,?,?,?,?)', [row(5, 1, '私聊消息')]),
        (f'INSERT INTO {two} VALUES (?,?,?,?,?,?,?,?,?,?)',
         [row(6, 1, zstandard.ZstdCompressor(write_checksum=True).compress('截断消息'.encode())[:-1])]),
    ])
    packed = zstandard.ZstdCompressor().compress('wxid_one:\n压缩消息 OK'.encode())
    db('message_1.db', names + f'CREATE TABLE {group}{schema}', [
        (f'INSERT INTO {group} VALUES (?,?,?,?,?,?,?,?,?,?)', [row(2, 0, packed)]),
    ])
    fts_time = int(time.time()) + 60
    db('message_fts.db', 'CREATE TABLE name2id(username); INSERT INTO name2id VALUES ("room@chatroom"),("wxid_one"); CREATE TABLE message_fts_v4_0(acontent,message_local_id,sort_seq,local_type,sender_id,create_time,session_id);', [
        ('INSERT INTO message_fts_v4_0 VALUES (?,?,?,?,?,?,?)', [('缓存索引文本', 4, 4, 1, 2, fts_time, 1)]),
    ])
    db('media_0.db', 'CREATE TABLE Name2Id(user_name); INSERT INTO Name2Id VALUES ("room@chatroom"); CREATE TABLE VoiceInfo(chat_name_id,svr_id,voice_data);', [
        ('INSERT INTO VoiceInfo VALUES (?,?,?)', [(1, 304, b'fake SILK')]),
    ])
    with patch.object(app, 'DEFAULT_EXPORT_DIR', tmp / 'exports'):
        for case in (init_config, doctor, verify, sessions, read_group, read_private, exports, decode_failures, fts, one_shard_layout,
                     protection_checks,
                     message_types, media_paths, image_copy, wxgf_conversion, voice_mock, voice_unavailable,
                     voice_codec, articles_mock, windows_encoding, fts_session_isolation):
            check(case.__name__, case)
    for name, status, detail in results:
        print(f'{status:4} {name} {detail}')
    print(f'{sum(status == "PASS" for _, status, _ in results)}/{len(results)} checks passed')
    sys.exit(any(status == 'FAIL' for _, status, _ in results))
