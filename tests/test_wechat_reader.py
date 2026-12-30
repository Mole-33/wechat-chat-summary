import sqlite3
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from listeners.wechat4_reader import EphemeralWeChatDB, WeChat4Reader
from vendor.wechat4_db import (
    PAGE_SZ,
    WeChatDB,
    _chatroom_display_name_index,
    _decrypt_page,
)


def _varint(value):
    output = bytearray()
    while value >= 0x80:
        output.append((value & 0x7F) | 0x80)
        value >>= 7
    output.append(value)
    return bytes(output)


def _bytes_field(number, value):
    value = value if isinstance(value, bytes) else value.encode("utf-8")
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _chatroom_member_record(username, display_name=""):
    member = _bytes_field(1, username)
    if display_name:
        member += _bytes_field(2, display_name)
    return _bytes_field(1, member)


class RangeQueryTests(unittest.TestCase):
    def test_chatroom_display_names_are_decoded_from_ext_buffer(self):
        blob = (
            _chatroom_member_record("wxid_alice", "Alice 的群昵称")
            + _chatroom_member_record("wxid_bob")
            + _bytes_field(9, b"ignored")
        )
        self.assertEqual(
            _chatroom_display_name_index(blob),
            {"wxid_alice": "Alice 的群昵称"},
        )
        self.assertEqual(_chatroom_display_name_index(b"\x0a\xff"), {})

    def test_nested_chatroom_member_wrapper_is_decoded(self):
        blob = _bytes_field(
            5, _chatroom_member_record("wxid_nested", "嵌套群昵称")
        )
        self.assertEqual(
            _chatroom_display_name_index(blob),
            {"wxid_nested": "嵌套群昵称"},
        )

    def test_group_members_include_group_specific_display_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE chat_room(id INTEGER, username TEXT, owner TEXT, ext_buffer BLOB);"
                "CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER);"
                "CREATE TABLE contact(id INTEGER, username TEXT, nick_name TEXT, remark TEXT);"
            )
            ext_buffer = _chatroom_member_record("wxid_alice", "群内 Alice")
            conn.execute("INSERT INTO chat_room VALUES(1, 'room@chatroom', 'wxid_alice', ?)", (ext_buffer,))
            conn.execute("INSERT INTO chatroom_member VALUES(1, 7)")
            conn.execute("INSERT INTO contact VALUES(7, 'wxid_alice', '微信 Alice', '备注 Alice')")
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)

            def contact_conn():
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current

            db._contact_conn = contact_conn
            members = db.get_group_members("room@chatroom")

        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["display_name"], "群内 Alice")
        self.assertTrue(members[0]["is_owner"])

    def test_group_listing_tolerates_missing_owner_and_member_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE chat_room(id INTEGER, username TEXT, ext_buffer BLOB);"
                "CREATE TABLE contact(id INTEGER, username TEXT, nick_name TEXT, remark TEXT);"
            )
            ext_buffer = _chatroom_member_record("wxid_alice", "群内 Alice")
            conn.execute("INSERT INTO chat_room VALUES(1, 'room@chatroom', ?)", (ext_buffer,))
            conn.execute("INSERT INTO contact VALUES(1, 'room@chatroom', '兼容群聊', '')")
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            db._db_files = []

            def contact_conn():
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current

            db._contact_conn = contact_conn
            groups = db.get_groups()
            members = db.get_group_members("room@chatroom")

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["name"], "兼容群聊")
        self.assertEqual(groups[0]["owner"], "")
        self.assertEqual(groups[0]["member_count"], 1)
        self.assertEqual(members[0]["username"], "wxid_alice")
        self.assertEqual(members[0]["display_name"], "群内 Alice")

    def test_ext_buffer_member_without_group_name_uses_wechat_nickname(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE chat_room(id INTEGER, username TEXT, ext_buffer BLOB);"
                "CREATE TABLE contact(id INTEGER, username TEXT, nick_name TEXT, remark TEXT);"
            )
            conn.execute(
                "INSERT INTO chat_room VALUES(1, 'room@chatroom', ?)",
                (_chatroom_member_record("wxid_bob"),),
            )
            conn.execute(
                "INSERT INTO contact VALUES(7, 'wxid_bob', '微信 Bob', '本机备注 Bob')"
            )
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            def contact_conn():
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current
            db._contact_conn = contact_conn
            members = db.get_group_members("room@chatroom")

        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["username"], "wxid_bob")
        self.assertEqual(members[0]["display_name"], "")
        self.assertEqual(members[0]["nick_name"], "微信 Bob")

    def test_group_member_schema_accepts_camel_case_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE ChatRoom(id INTEGER, userName TEXT, extBuffer BLOB);"
                "CREATE TABLE ChatRoomMember(roomId INTEGER, memberId INTEGER);"
                "CREATE TABLE Contact(id INTEGER, userName TEXT, nickName TEXT, remark TEXT);"
            )
            conn.execute(
                "INSERT INTO ChatRoom VALUES(1, 'room@chatroom', ?)",
                (_chatroom_member_record("wxid_alice", "群昵称"),),
            )
            conn.execute("INSERT INTO ChatRoomMember VALUES(1, 9)")
            conn.execute(
                "INSERT INTO Contact VALUES(9, 'wxid_alice', '微信昵称', '备注名')"
            )
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            db._db_files = []
            def contact_conn():
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current
            db._contact_conn = contact_conn
            members = db.get_group_members("room@chatroom")
            groups = db.get_groups()

        self.assertEqual(members[0]["display_name"], "群昵称")
        self.assertEqual(members[0]["nick_name"], "微信昵称")
        self.assertEqual(groups[0]["username"], "room@chatroom")

    def test_group_listing_falls_back_to_contact_rows_without_chat_room(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE contact(id INTEGER, username TEXT, nick_name TEXT, remark TEXT)"
            )
            conn.execute("INSERT INTO contact VALUES(1, 'fallback@chatroom', '备用群名', '')")
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            db._db_files = []

            def contact_conn():
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current

            db._contact_conn = contact_conn
            groups = db.get_groups()

        self.assertEqual(groups[0]["username"], "fallback@chatroom")
        self.assertEqual(groups[0]["name"], "备用群名")

    def test_group_listing_falls_back_to_session_when_contact_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "session.db")
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE SessionTable(username TEXT)")
            conn.executemany(
                "INSERT INTO SessionTable VALUES(?)",
                [("session-room@chatroom",), ("filehelper",)],
            )
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            db._db_files = [("session.db", path, os.path.getsize(path))]
            db._contact_conn = lambda: None

            def open_db(_rel):
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current

            db._open = open_db
            groups = db.get_groups()

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["username"], "session-room@chatroom")
        self.assertEqual(groups[0]["name"], "session-room@chatroom")

    def test_self_info_resolves_account_directory_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE contact(username TEXT, alias TEXT, nick_name TEXT, remark TEXT)"
            )
            conn.execute(
                "INSERT INTO contact VALUES('wxid_internal', 'friendly_name', '账号昵称', '')"
            )
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            db.account = "friendly_name_abcd"
            db._db_files = [("contact.db", path, os.path.getsize(path))]

            def open_db(_rel):
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current

            db._open = open_db
            info = db.get_self_info()

        self.assertEqual(info["username"], "wxid_internal")
        self.assertEqual(info["nick_name"], "账号昵称")

    def test_group_fallback_nickname_ignores_contact_remark(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE contact(username TEXT, nick_name TEXT, remark TEXT)"
            )
            conn.execute(
                "INSERT INTO contact VALUES('wxid_alice', '微信 Alice', '本机备注 Alice')"
            )
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            db._db_files = [("contact.db", path, os.path.getsize(path))]

            def open_db(_rel):
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current

            db._open = open_db
            nickname = db.get_nickname("wxid_alice")

        self.assertEqual(nickname, "微信 Alice")

    def test_reader_prefers_group_name_for_members_and_self(self):
        class FakeDB:
            wxid = "wxid_self"

            def __init__(self):
                self.member_reads = 0

            def get_group_members(self, _group_id):
                self.member_reads += 1
                return [
                    {
                        "username": "wxid_alice", "display_name": "群内 Alice",
                        "remark": "备注 Alice", "nick_name": "微信 Alice",
                    },
                    {
                        "username": "wxid_self", "display_name": "群内的我",
                        "remark": "", "nick_name": "账号昵称",
                    },
                    {
                        "username": "wxid_bob", "display_name": "   ",
                        "remark": "本机备注 Bob", "nick_name": "微信 Bob",
                    },
                ]

            def get_self_info(self):
                return {"nick_name": "账号昵称"}

        reader = WeChat4Reader()
        reader.db = FakeDB()
        incoming = reader._convert("room", "群", {
            "local_id": 1, "sort_seq": 1, "type": "文本", "sender_id": 7,
            "sender_username": "wxid_alice", "create_time": 1789574400, "content": "测试",
        })
        outgoing = reader._convert("room", "群", {
            "local_id": 2, "sort_seq": 2, "type": "文本", "sender_id": 2,
            "sender_username": "", "create_time": 1789574401, "content": "测试",
        })
        no_group_name = reader._convert("room", "群", {
            "local_id": 3, "sort_seq": 3, "type": "文本", "sender_id": 8,
            "sender_username": "wxid_bob", "create_time": 1789574402, "content": "测试",
        })
        self.assertEqual(incoming.sender_nickname, "群内 Alice")
        self.assertEqual(outgoing.sender_nickname, "群内的我")
        self.assertEqual(no_group_name.sender_nickname, "微信 Bob")
        self.assertEqual(reader.db.member_reads, 1)

        with patch("listeners.wechat4_reader.time.monotonic", return_value=10_000):
            reader._member_cache_time["room"] = 0
            reader._members("room")
        self.assertEqual(reader.db.member_reads, 2)

    def test_self_fallback_uses_wechat_nickname_not_contact_remark(self):
        class FakeDB:
            wxid = "wxid_self"

            def get_group_members(self, _group_id):
                return []

            def get_self_info(self):
                return {
                    "username": "wxid_self", "remark": "本机备注名",
                    "nick_name": "微信昵称",
                }

        reader = WeChat4Reader()
        reader.db = FakeDB()
        message = reader._convert("room", "群", {
            "local_id": 1, "sort_seq": 1, "type": "文本", "sender_id": 3,
            "sender_username": "", "create_time": 1789574400, "content": "测试",
        })
        self.assertEqual(message.sender_nickname, "微信昵称")

    def test_connected_account_header_does_not_use_contact_remark(self):
        class FakeDB:
            wxid = "wxid_self"
            _keys = {"message/message_0.db": b"key"}
            master_key = b"master"
            unkeyed = []

            def _message_dbs(self):
                return ["message/message_0.db"]

            def _key_works(self, _rel):
                return True

            def get_self_info(self):
                return {
                    "username": "wxid_self", "nick_name": "",
                    "remark": "本机备注名",
                }

        reader = WeChat4Reader()
        with patch("listeners.wechat4_reader.EphemeralWeChatDB", return_value=FakeDB()):
            info = reader.connect("account-a")
        try:
            self.assertEqual(info["nickname"], "wxid_self")
        finally:
            reader.close()

    def test_ephemeral_key_loading_rejects_a_different_running_account(self):
        db = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
        db._db_files = []
        db.account = "wxid_selected_abcd"
        db.extract_master_key = lambda: ("00" * 32, 1, "wxid_running")
        db.extract_keys = lambda: self.fail("账号不匹配时不应继续扫描数据库密钥")

        with self.assertRaisesRegex(RuntimeError, "当前微信进程登录的是"):
            db._load_or_extract_keys()

        self.assertEqual(db._keys, {})
        self.assertIsNone(db.master_key)

    def test_ephemeral_key_cache_is_disabled(self):
        db = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
        db._keys = {"message.db": b"secret"}
        self.assertIsNone(db._stable_key_file())
        self.assertIsNone(db._save_keys())

    def test_parallel_file_decryption_preserves_page_order(self):
        key = bytes(range(32))
        pages = [os.urandom(PAGE_SZ) for _ in range(5)]
        expected = b"".join(_decrypt_page(key, page, index) for index, page in enumerate(pages, 1))
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "encrypted.db")
            dst = os.path.join(tmp, "decrypted.db")
            with open(src, "wb") as handle:
                handle.write(b"".join(pages))
            WeChatDB.__new__(WeChatDB)._decrypt_file(src, dst, key)
            with open(dst, "rb") as handle:
                actual = handle.read()
        self.assertEqual(actual, expected)

    def test_database_range_query_filters_before_conversion(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE Msg_test(local_id INT, local_type INT, real_sender_id INT, "
            "create_time INT, message_content TEXT, source BLOB, packed_info_data BLOB, "
            "compress_content BLOB, server_id INT, sort_seq INT)"
        )
        conn.execute("CREATE INDEX Msg_test_SORTSEQ ON Msg_test(sort_seq)")
        conn.executemany(
            "INSERT INTO Msg_test VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                (1, 1, 2, 100, "before", None, None, None, 1, 100_000),
                (2, 3, 2, 150, "image", None, None, None, 2, 150_000),
                (3, 1, 2, 180, "inside", None, None, None, 3, 180_000),
                (4, 1, 2, 220, "after", None, None, None, 4, 220_000),
                (5, (57 << 32) | 1, 2, 190, "composite text", None, None, None, 5, 190_000),
            ],
        )
        db = WeChatDB.__new__(WeChatDB)
        db._run_msg_query = lambda _user, build: build([(conn, "Msg_test")])
        db._sender_id_index = lambda: {}
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            rows = db.get_messages_in_range("room", 120, 200, text_only=True)
        finally:
            conn.close()
        self.assertEqual([row["content"] for row in rows], ["inside", "composite text"])
        self.assertTrue(any("INDEXED BY Msg_test_SORTSEQ" in sql for sql in statements))

    def test_database_range_query_merges_shards_in_time_order(self):
        conns = []
        for suffix, values in (
            ("a", [(1, 1, 2, 180, "later", None, None, None, 1, 180_000)]),
            ("b", [(1, 1, 3, 140, "earlier", None, None, None, 2, 140_000)]),
        ):
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            table = f"Msg_{suffix}"
            conn.execute(
                f"CREATE TABLE {table}(local_id INT, local_type INT, real_sender_id INT, "
                "create_time INT, message_content TEXT, source BLOB, packed_info_data BLOB, "
                "compress_content BLOB, server_id INT, sort_seq INT)"
            )
            conn.execute(f"CREATE INDEX {table}_SORTSEQ ON {table}(sort_seq)")
            conn.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?,?,?,?,?,?)", values)
            conns.append((conn, table))
        db = WeChatDB.__new__(WeChatDB)
        db._run_msg_query = lambda _user, build: build(conns)
        db._sender_id_index = lambda: {}
        try:
            rows = db.get_messages_in_range("room", 120, 200, text_only=True)
        finally:
            for conn, _table in conns:
                conn.close()
        self.assertEqual([row["content"] for row in rows], ["earlier", "later"])

    def test_message_query_tolerates_missing_optional_columns(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE Msg_test(local_id INT, local_type INT, real_sender_id INT, "
            "create_time INT, message_content TEXT, sort_seq INT)"
        )
        conn.execute("CREATE INDEX Msg_test_SORTSEQ ON Msg_test(sort_seq)")
        conn.execute(
            "INSERT INTO Msg_test VALUES(1, 1, 3, 150, '兼容文本', 150000)"
        )
        db = WeChatDB.__new__(WeChatDB)
        db._run_msg_query = lambda _user, build: build([(conn, "Msg_test")])
        try:
            rows = db.get_messages_in_range("room@chatroom", 100, 200, text_only=True)
        finally:
            conn.close()
        self.assertEqual(rows[0]["content"], "兼容文本")
        self.assertEqual(rows[0]["server_id"], 0)

    def test_new_message_pagination_does_not_drop_cross_shard_rows(self):
        conns = []
        for shard_index in range(2):
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            table = f"Msg_{shard_index}"
            conn.execute(
                f"CREATE TABLE {table}(local_id INT, local_type INT, real_sender_id INT, "
                "create_time INT, message_content TEXT, source BLOB, packed_info_data BLOB, "
                "compress_content BLOB, server_id INT, sort_seq INT)"
            )
            conn.execute(f"CREATE INDEX {table}_SORTSEQ ON {table}(sort_seq)")
            values = []
            for local_id in range(1, 351):
                sort_seq = local_id * 2 + shard_index
                values.append((
                    local_id, 1, 2, sort_seq, f"{shard_index}-{local_id}",
                    None, None, None, sort_seq, sort_seq,
                ))
            conn.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?,?,?,?,?,?)", values)
            conns.append((conn, table))
        db = WeChatDB.__new__(WeChatDB)
        db._run_msg_query = lambda _user, build: build(conns)
        try:
            first = db.get_new_messages("room", since_seq=0, limit=500, offset=0)
            second = db.get_new_messages("room", since_seq=0, limit=500, offset=500)
        finally:
            for conn, _table in conns:
                conn.close()
        combined = first + second
        self.assertEqual(len(first), 500)
        self.assertEqual(len(second), 200)
        self.assertEqual(len({row["content"] for row in combined}), 700)
        self.assertEqual(
            [row["sort_seq"] for row in combined],
            sorted(row["sort_seq"] for row in combined),
        )

    def test_reader_drains_all_live_pages_before_advancing_watermark(self):
        class FakeDB:
            def __init__(self):
                self.calls = []

            def get_new_messages(self, _group_id, since_seq, limit, offset):
                self.calls.append((since_seq, limit, offset))
                end = min(offset + limit, 601)
                return [
                    {
                        "local_id": index, "sort_seq": index, "type": "文本",
                        "sender_id": "wxid_sender", "sender_username": "wxid_sender",
                        "create_time": 1789689600 + index, "content": str(index),
                    }
                    for index in range(offset + 1, end + 1)
                ]

        reader = WeChat4Reader()
        reader.db = FakeDB()
        reader._members = lambda _group_id: {"wxid_sender": "发送者"}
        result = reader.read_new("room", "群", 0)
        self.assertEqual(len(result["messages"]), 601)
        self.assertEqual(result["latest_seq"], 601)
        self.assertEqual(reader.db.calls, [(0, 500, 0), (0, 500, 500)])

    def test_same_sequence_late_message_is_not_lost_or_duplicated(self):
        existing = {
            "local_id": 1, "server_id": 1001, "sort_seq": 100,
            "type": "文本", "sender_id": "wxid_sender",
            "sender_username": "wxid_sender", "create_time": 100,
            "content": "已存在",
        }
        late = dict(existing, local_id=2, server_id=1002, content="稍后写入")

        class FakeDB:
            wxid = "self"
            def __init__(self):
                self.calls = []
            def get_messages(self, _group_id, limit):
                self.assert_limit = limit
                return [existing]
            def get_new_messages(self, _group_id, since_seq, limit, offset):
                self.calls.append((since_seq, limit, offset))
                return [existing, late] if offset == 0 else []
            def get_group_members(self, _group_id):
                return [{
                    "username": "wxid_sender", "display_name": "群昵称",
                    "nick_name": "微信昵称", "remark": "备注名",
                }]

        reader = WeChat4Reader()
        reader.db = FakeDB()
        watermark = reader.latest_sequence("room@chatroom")
        result = reader.read_new("room@chatroom", "群", watermark)
        self.assertEqual([item.content for item in result["messages"]], ["稍后写入"])
        self.assertEqual(result["latest_seq"], 100)
        self.assertEqual(reader.db.calls, [(99, 500, 0)])

    def test_live_cursor_does_not_advance_when_name_resolution_fails(self):
        class FakeDB:
            wxid = "self"
            def get_group_members(self, _group_id):
                raise RuntimeError("contact database busy")

        reader = WeChat4Reader()
        reader.db = FakeDB()
        original = (10, {("server", "old")})
        reader._live_seen["room@chatroom"] = original
        with self.assertRaisesRegex(RuntimeError, "contact database busy"):
            reader._convert_live_rows("room@chatroom", "群", 10, [{
                "local_id": 2, "server_id": "new", "sort_seq": 11,
                "type": "文本", "sender_id": "wxid_new",
                "sender_username": "wxid_new", "create_time": 11,
                "content": "新消息",
            }])
        self.assertEqual(reader._live_seen["room@chatroom"], original)

    def test_unknown_live_sender_forces_group_name_refresh(self):
        class FakeDB:
            wxid = "self"
            def __init__(self):
                self.member_reads = 0
            def get_group_members(self, _group_id):
                self.member_reads += 1
                if self.member_reads == 1:
                    return []
                return [{
                    "username": "wxid_new", "display_name": "新成员群昵称",
                    "nick_name": "微信昵称", "remark": "本机备注",
                }]

        reader = WeChat4Reader()
        reader.db = FakeDB()
        members = reader._members_for_rows("room@chatroom", [{
            "sender_username": "wxid_new",
        }])
        self.assertEqual(members["wxid_new"], "新成员群昵称")
        self.assertEqual(reader.db.member_reads, 2)

    def test_reader_batch_queries_all_groups_once(self):
        class FakeDB:
            wxid = "self"
            def __init__(self):
                self.cursors = None
            def get_new_messages_batch(self, cursors):
                self.cursors = cursors
                return {
                    group_id: [{
                        "local_id": index, "server_id": index,
                        "sort_seq": 20 + index, "type": "文本",
                        "sender_id": "wxid_sender",
                        "sender_username": "wxid_sender",
                        "create_time": 1789689600 + index,
                        "content": group_id,
                    }]
                    for index, group_id in enumerate(cursors, 1)
                }
            def get_group_members(self, _group_id):
                return [{
                    "username": "wxid_sender", "display_name": "群昵称",
                    "nick_name": "微信昵称", "remark": "",
                }]

        reader = WeChat4Reader()
        reader.db = FakeDB()
        groups = [
            {"id": "a@chatroom", "name": "A"},
            {"id": "b@chatroom", "name": "B"},
        ]
        result = reader.read_new_many(
            groups, {"a@chatroom": 10, "b@chatroom": 20},
        )
        self.assertEqual(reader.db.cursors, {"a@chatroom": 9, "b@chatroom": 19})
        self.assertEqual(set(result), {"a@chatroom", "b@chatroom"})
        self.assertEqual(result["a@chatroom"]["messages"][0].sender_nickname, "群昵称")

    def test_group_message_prefix_overrides_wrong_numeric_sender_mapping(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE Msg_test(local_id INT, local_type INT, real_sender_id INT, "
            "create_time INT, message_content TEXT, source BLOB, packed_info_data BLOB, "
            "compress_content BLOB, server_id INT, sort_seq INT)"
        )
        conn.execute("CREATE INDEX Msg_test_SORTSEQ ON Msg_test(sort_seq)")
        conn.execute(
            "INSERT INTO Msg_test VALUES(?,?,?,?,?,?,?,?,?,?)",
            (1, 1, 227, 1789689600, "wxid_alice:\n真正内容", None, None, None, 1, 1789689600000),
        )
        db = WeChatDB.__new__(WeChatDB)
        db._run_msg_query = lambda _user, build: build([(conn, "Msg_test")])
        db._sender_id_index = lambda: {227: "wxid_wrong"}
        try:
            rows = db.get_messages_in_range(
                "room@chatroom", 1789689500, 1789689700, text_only=True,
            )
        finally:
            conn.close()
        self.assertEqual(rows[0]["sender_username"], "wxid_alice")
        self.assertEqual(rows[0]["content"], "真正内容")

    def test_group_batch_recovers_missing_prefix_from_same_group_sender(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE Msg_test(local_id INT, local_type INT, real_sender_id INT, "
            "create_time INT, message_content TEXT, source BLOB, packed_info_data BLOB, "
            "compress_content BLOB, server_id INT, sort_seq INT)"
        )
        conn.execute("CREATE INDEX Msg_test_SORTSEQ ON Msg_test(sort_seq)")
        conn.executemany(
            "INSERT INTO Msg_test VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                (1, 1, 105, 1789689600, "偶发无前缀内容", None, None, None, 1, 1789689600000),
                (2, 1, 105, 1789689601, "q27420189:\n正常内容", None, None, None, 2, 1789689601000),
            ],
        )
        db = WeChatDB.__new__(WeChatDB)
        db._run_msg_query = lambda _user, build: build([(conn, "Msg_test")])
        try:
            rows = db.get_messages_in_range(
                "room@chatroom", 1789689500, 1789689700, text_only=True,
            )
        finally:
            conn.close()
        self.assertEqual([row["sender_username"] for row in rows], ["q27420189", "q27420189"])
        self.assertEqual(rows[0]["content"], "偶发无前缀内容")

    def test_group_message_without_prefix_never_uses_wrong_numeric_index(self):
        row = {
            "local_id": 1, "local_type": 1, "real_sender_id": 227,
            "create_time": 1789689600, "message_content": "无前缀内容",
            "compress_content": None, "server_id": 1, "sort_seq": 1,
        }
        db = WeChatDB.__new__(WeChatDB)
        db._sender_id_index = lambda: {227: "wxid_wrong"}
        converted = db._msg_row_to_dict(row, "room@chatroom")
        self.assertEqual(converted["sender_username"], "")
        self.assertEqual(converted["content"], "无前缀内容")
        self.assertFalse(converted["is_self"])

    def test_current_wechat_group_sender_three_is_self(self):
        row = {
            "local_id": 1, "local_type": 1, "real_sender_id": 3,
            "create_time": 1789689600, "message_content": "本人消息",
            "compress_content": None, "server_id": 1, "sort_seq": 1,
        }
        db = WeChatDB.__new__(WeChatDB)
        converted = db._msg_row_to_dict(row, "room@chatroom")
        self.assertTrue(converted["is_self"])
        self.assertEqual(converted["sender_username"], "")

        class FakeDB:
            wxid = "wxid_self"

            def get_group_members(self, _group_id):
                return [{
                    "username": "wxid_self", "display_name": "我的群昵称",
                    "remark": "通讯录备注", "nick_name": "微信昵称",
                }]

            def get_self_info(self):
                return {"remark": "通讯录备注", "nick_name": "微信昵称"}

        reader = WeChat4Reader()
        reader.db = FakeDB()
        message = reader._convert("room@chatroom", "群", converted)
        self.assertEqual(message.sender_nickname, "我的群昵称")
        self.assertEqual(message.sender_id, "wxid_self")

    def test_reader_uses_single_range_query_and_reports_progress(self):
        class FakeDB:
            wxid = "self"

            def get_messages_in_range(self, group_id, start_ts, end_ts, text_only, max_rows):
                self.args = (group_id, start_ts, end_ts, text_only, max_rows)
                return [{
                    "local_id": 1, "sort_seq": 11, "type": "文本", "sender_id": 2,
                    "sender_username": "", "create_time": start_ts, "content": "测试",
                }]

            def get_self_info(self):
                return {"nick_name": "我"}

            def get_group_members(self, _group_id):
                return []

        reader = WeChat4Reader()
        reader.db = FakeDB()
        events = []
        start = datetime(2026, 9, 17, 0, 0)
        end = datetime(2026, 9, 17, 13, 0)
        messages = reader.read_range(
            "room", "群", start, end, progress=lambda percent, text: events.append((percent, text)),
        )
        self.assertEqual(len(messages), 1)
        self.assertEqual(reader.db.args, ("room", int(start.timestamp()), int(end.timestamp()), True, 250_001))
        self.assertEqual(events[0][0], 5)
        self.assertEqual(events[-1][0], 100)

    def test_missing_numeric_sender_mapping_does_not_query_contact_per_message(self):
        class FakeDB:
            wxid = "self"

            def get_group_members(self, _group_id):
                return [{
                    "username": "", "display_name": "错误名称",
                    "remark": "", "nick_name": "",
                }]

            def get_nickname(self, _sender_id):
                raise AssertionError("内部数字 sender_id 不应查询 contact.db")

        reader = WeChat4Reader()
        reader.db = FakeDB()
        message = reader._convert("room", "群", {
            "local_id": 1, "sort_seq": 1, "type": "文本", "sender_id": 999,
            "sender_username": "", "create_time": 1789574400, "content": "测试",
        })
        self.assertEqual(message.sender_nickname, "未知成员")

    def test_self_info_is_cached_across_multiple_outgoing_messages(self):
        class FakeDB:
            wxid = "wxid_self"

            def __init__(self):
                self.self_info_calls = 0

            def get_group_members(self, _group_id):
                return []

            def get_self_info(self):
                self.self_info_calls += 1
                return {"username": "wxid_self", "nick_name": "缓存昵称"}

        reader = WeChat4Reader()
        reader.db = FakeDB()
        for seq in range(1, 6):
            msg = reader._convert("room@chatroom", "群", {
                "local_id": seq, "sort_seq": seq, "type": "文本", "sender_id": 3,
                "sender_username": "", "create_time": 1789574400 + seq, "content": f"消息{seq}",
            })
            self.assertEqual(msg.sender_nickname, "缓存昵称")
        self.assertEqual(reader.db.self_info_calls, 1)

    def test_get_groups_chunks_large_member_sets_without_sql_limit_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE chat_room(id INTEGER, username TEXT, owner TEXT, ext_buffer BLOB);"
                "CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER);"
                "CREATE TABLE contact(id INTEGER, username TEXT, nick_name TEXT, remark TEXT);"
            )
            conn.execute("INSERT INTO chat_room VALUES(1, 'big@chatroom', 'wxid_1', NULL)")
            conn.execute("INSERT INTO contact VALUES(10000, 'big@chatroom', '大群', '')")
            contacts = [(i, f"wxid_{i}", f"成员{i}", "") for i in range(1, 1101)]
            links = [(1, i) for i in range(1, 1101)]
            conn.executemany("INSERT INTO contact VALUES(?,?,?,?)", contacts)
            conn.executemany("INSERT INTO chatroom_member VALUES(?,?)", links)
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            db._db_files = []

            def contact_conn():
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current

            db._contact_conn = contact_conn
            groups = db.get_groups()

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["member_count"], 1100)
        self.assertEqual(len(groups[0]["members"]), 1100)

    def test_read_db_page1_cache_reads_each_database_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "a.db")
            p2 = os.path.join(tmp, "short.db")
            with open(p1, "wb") as handle:
                handle.write(b"\x11" * PAGE_SZ)
            with open(p2, "wb") as handle:
                handle.write(b"too-short")
            db = WeChatDB.__new__(WeChatDB)
            db._db_files = [("a.db", p1, PAGE_SZ), ("short.db", p2, 9)]
            cache = db._read_db_page1_cache()
        self.assertEqual(list(cache.keys()), ["a.db"])
        self.assertEqual(len(cache["a.db"]), PAGE_SZ)

    def test_find_msg_tables_batch_resolves_multiple_chats_across_shards(self):
        from vendor.wechat4_db import _md5_hex

        conns = []
        users = ["roomA@chatroom", "roomB@chatroom", "missing@chatroom"]
        try:
            c1 = sqlite3.connect(":memory:")
            c1.execute(f"CREATE TABLE Msg_{_md5_hex(b'roomA@chatroom')} (id INT)")
            c2 = sqlite3.connect(":memory:")
            c2.execute(f"CREATE TABLE Msg_{_md5_hex(b'roomA@chatroom')} (id INT)")
            c2.execute(f"CREATE TABLE Msg_{_md5_hex(b'roomB@chatroom')} (id INT)")
            conns = [c1, c2]
            db = WeChatDB.__new__(WeChatDB)
            found = db._find_msg_tables_batch(users, conns)
        finally:
            for c in conns:
                c.close()
        self.assertEqual(len(found["roomA@chatroom"]), 2)
        self.assertEqual(len(found["roomB@chatroom"]), 1)
        self.assertEqual(found["missing@chatroom"], [])

    def test_zstd_decompress_reuses_thread_local_context(self):
        from vendor.wechat4_db import _get_zstd_module, _zstd_decompress

        zstd = _get_zstd_module()
        if zstd is None:
            self.skipTest("zstandard not installed")
        cctx = zstd.ZstdCompressor()
        blob1 = cctx.compress("第一条压缩消息".encode("utf-8"))
        blob2 = cctx.compress("第二条压缩消息".encode("utf-8"))
        self.assertEqual(_zstd_decompress(zstd, blob1), "第一条压缩消息")
        self.assertEqual(_zstd_decompress(zstd, blob2), "第二条压缩消息")

    def test_unknown_non_digit_sender_nickname_is_cached_in_members_map(self):
        class FakeDB:
            wxid = "wxid_self"

            def __init__(self):
                self.lookup_calls = 0

            def get_group_members(self, _group_id):
                return []

            def get_nickname(self, username):
                self.lookup_calls += 1
                return f"昵称_{username}"

        reader = WeChat4Reader()
        reader.db = FakeDB()
        members = {}
        for seq in range(1, 5):
            msg = reader._convert("room@chatroom", "群", {
                "local_id": seq, "sort_seq": seq, "type": "文本", "sender_id": "wxid_guest",
                "sender_username": "wxid_guest", "create_time": 1789574400 + seq, "content": f"hi {seq}",
            }, members=members)
            self.assertEqual(msg.sender_nickname, "昵称_wxid_guest")
        self.assertEqual(reader.db.lookup_calls, 1)

    def test_sqlite_ro_uri_opens_paths_with_hash_and_percent_characters(self):
        from vendor.wechat4_db import _sqlite_ro_uri

        with tempfile.TemporaryDirectory() as tmp:
            tricky_dir = os.path.join(tmp, "user#1 %test")
            os.makedirs(tricky_dir, exist_ok=True)
            db_path = os.path.join(tricky_dir, "msg#0.db")
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE t(v INTEGER)")
            conn.execute("INSERT INTO t VALUES(42)")
            conn.commit()
            conn.close()

            ro_conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True)
            try:
                self.assertEqual(ro_conn.execute("SELECT v FROM t").fetchone()[0], 42)
            finally:
                ro_conn.close()

    def test_get_groups_without_members_returns_counts_lightweight(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "contact.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE chat_room(id INTEGER, username TEXT, owner TEXT, ext_buffer BLOB);"
                "CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER);"
                "CREATE TABLE contact(id INTEGER, username TEXT, nick_name TEXT, remark TEXT);"
            )
            conn.execute("INSERT INTO chat_room VALUES(1, 'g1@chatroom', 'wxid_1', NULL)")
            conn.execute("INSERT INTO contact VALUES(100, 'g1@chatroom', '测试群', '')")
            conn.executemany("INSERT INTO chatroom_member VALUES(1, ?)", [(i,) for i in range(1, 26)])
            conn.commit()
            conn.close()

            db = WeChatDB.__new__(WeChatDB)
            db._db_files = []

            def contact_conn():
                current = sqlite3.connect(path)
                current.row_factory = sqlite3.Row
                return current

            db._contact_conn = contact_conn
            groups = db.get_groups(include_members=False)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["name"], "测试群")
        self.assertEqual(groups[0]["member_count"], 25)
        self.assertEqual(groups[0]["members"], [])

    def test_keys_from_candidates_matches_via_salt_index(self):
        import hashlib
        import hmac as hmac_mod
        import struct
        from vendor.wechat4_db import RESERVE_SZ, _pbkdf2

        key = bytes(range(1, 33))
        salt = bytes(range(101, 117))
        body = b"\x22" * (PAGE_SZ - RESERVE_SZ - 16)
        iv = b"\x00" * 16
        mac_salt = bytes(b ^ 0x3A for b in salt)
        mac_key = _pbkdf2(key, mac_salt, 2)
        hm = hmac_mod.new(mac_key, body + iv, hashlib.sha512)
        hm.update(struct.pack("<I", 1))
        page1 = salt + body + iv + hm.digest()
        self.assertEqual(len(page1), PAGE_SZ)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "msg_0.db")
            with open(db_path, "wb") as f:
                f.write(page1)
            db = WeChatDB.__new__(WeChatDB)
            db._db_files = [("message/msg_0.db", db_path, PAGE_SZ)]
            matched = db._keys_from_candidates({(key, salt)})
        self.assertEqual(matched.get("message/msg_0.db"), key + salt)

    def test_safe_timestamp_and_close_tolerates_windows_file_lock(self):
        from listeners.wechat4_reader import _safe_timestamp

        self.assertEqual(_safe_timestamp(-5), datetime(1970, 1, 1))
        self.assertEqual(_safe_timestamp(0), datetime(1970, 1, 1))
        self.assertEqual(_safe_timestamp(1789689600000), datetime.fromtimestamp(1789689600))
        self.assertEqual(_safe_timestamp(999999999999999999), datetime(1970, 1, 1))

        class LockedTemp:
            def __init__(self, name):
                self.name = name
                self.calls = 0

            def cleanup(self):
                self.calls += 1
                raise PermissionError("antivirus file lock")

        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "locked")
            os.makedirs(sub)
            reader = WeChat4Reader()
            locked = LockedTemp(sub)
            reader._temp = locked
            with patch("listeners.wechat4_reader.time.sleep"):
                reader.close()
            self.assertEqual(locked.calls, 2)
            self.assertIsNone(reader._temp)
            self.assertFalse(os.path.exists(sub))

    @staticmethod
    def _make_reserved_sqlite_bytes(setup_sql, rows):
        """Create a real SQLite DB with 80-byte SQLCipher-compatible page reserve."""
        import struct

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "plain.db")
            conn = sqlite3.connect(p)
            try:
                conn.execute("PRAGMA page_size=4096")
                conn.execute("PRAGMA user_version=1")
                conn.commit()
            finally:
                conn.close()
            with open(p, "rb") as handle:
                raw = bytearray(handle.read())
            raw[20] = 80  # reserve_bytes = 80 (SQLCipher 4 IV + HMAC)
            # Update empty page-1 B-tree header cell_content_area to usable_size (4096 - 80).
            struct.pack_into(">H", raw, 105, PAGE_SZ - 80)
            with open(p, "wb") as handle:
                handle.write(raw)
            conn = sqlite3.connect(p)
            try:
                conn.executescript(setup_sql)
                for sql, params in rows:
                    conn.execute(sql, params)
                conn.commit()
            finally:
                conn.close()
            with open(p, "rb") as handle:
                return handle.read()

    @staticmethod
    def _encrypt_sqlcipher_db(plain_bytes, key, salt):
        import hashlib
        import hmac as hmac_mod
        import struct
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from vendor.wechat4_db import RESERVE_SZ, _pbkdf2

        aes_alg = algorithms.AES(key)
        mac_salt = bytes(b ^ 0x3A for b in salt)
        mac_key = _pbkdf2(key, mac_salt, 2)
        out = bytearray()
        total_pages = len(plain_bytes) // PAGE_SZ
        for pgno in range(1, total_pages + 1):
            page = plain_bytes[(pgno - 1) * PAGE_SZ: pgno * PAGE_SZ]
            iv = os.urandom(16)
            enc = Cipher(aes_alg, modes.CBC(iv)).encryptor()
            if pgno == 1:
                ct = enc.update(page[16: PAGE_SZ - RESERVE_SZ]) + enc.finalize()
                hm = hmac_mod.new(mac_key, ct + iv, hashlib.sha512)
                hm.update(struct.pack("<I", 1))
                out.extend(salt + ct + iv + hm.digest())
            else:
                ct = enc.update(page[0: PAGE_SZ - RESERVE_SZ]) + enc.finalize()
                hm = hmac_mod.new(mac_key, ct + iv, hashlib.sha512)
                hm.update(struct.pack("<I", pgno))
                out.extend(ct + iv + hm.digest())
        return bytes(out)

    @staticmethod
    def _build_wal_frame(pgno, commit_pages, frame_salt, enc_page):
        import struct
        hdr = struct.pack(">II", pgno, commit_pages) + frame_salt + (b"\x00" * 8)
        return hdr + enc_page

    def test_merge_wal_preallocated_stops_at_old_salt_and_commits_atomically(self):
        import struct
        from vendor.wechat4_db import _verify_enc_key

        key = bytes(range(10, 42))
        salt = bytes(range(50, 66))
        setup = "CREATE TABLE items(id INTEGER PRIMARY KEY, val TEXT);"
        v1_plain = self._make_reserved_sqlite_bytes(setup, [("INSERT INTO items VALUES(?,?)", (1, "v1"))])
        v2_plain = self._make_reserved_sqlite_bytes(setup, [
            ("INSERT INTO items VALUES(?,?)", (1, "v1")),
            ("INSERT INTO items VALUES(?,?)", (2, "v2_committed")),
        ])
        v3_plain = self._make_reserved_sqlite_bytes(setup, [
            ("INSERT INTO items VALUES(?,?)", (1, "v1")),
            ("INSERT INTO items VALUES(?,?)", (2, "v2_committed")),
            ("INSERT INTO items VALUES(?,?)", (3, "v3_later")),
        ])
        v1_enc = self._encrypt_sqlcipher_db(v1_plain, key, salt)
        v2_enc = self._encrypt_sqlcipher_db(v2_plain, key, salt)
        v3_enc = self._encrypt_sqlcipher_db(v3_plain, key, salt)
        self.assertTrue(_verify_enc_key(key, v1_enc[:PAGE_SZ]))

        wal_salt = b"\xde\x38\xf1\xd3\x40\xe2\xb4\xa1"
        old_salt = b"\xde\x38\xf1\xd2\x11\x22\x33\x44"
        wal_hdr = b"\x37\x7f\x06\x82" + struct.pack(">III", 3007000, PAGE_SZ, 1) + wal_salt + (b"\x00" * 8)

        # Build v2 changed pages into frames 0..k-1 with commit on last frame.
        v2_pages = len(v2_enc) // PAGE_SZ
        v2_frames = [
            (p, v2_enc[(p - 1) * PAGE_SZ: p * PAGE_SZ])
            for p in range(1, v2_pages + 1)
        ]
        # Trailing uncommitted frame (commit=0) + stale old-salt frame + 112-byte WCDB 4 MiB padding.
        v3_pages = len(v3_enc) // PAGE_SZ
        v3_frames = [
            (p, v3_enc[(p - 1) * PAGE_SZ: p * PAGE_SZ])
            for p in range(1, v3_pages + 1)
        ]
        stale_frame = self._build_wal_frame(1, len(v1_enc) // PAGE_SZ, old_salt, v1_enc[:PAGE_SZ])

        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, "decrypted.db")
            wal_path = os.path.join(tmp, "msg.db-wal")
            with open(dst, "wb") as f:
                f.write(v1_plain)

            raw_wal = bytearray(wal_hdr)
            for idx, (pgno, enc_p) in enumerate(v2_frames):
                commit = v2_pages if idx == len(v2_frames) - 1 else 0
                raw_wal.extend(self._build_wal_frame(pgno, commit, wal_salt, enc_p))
            # Append an uncommitted frame of v3 (commit=0), followed by stale old-salt frame + 112B pad.
            raw_wal.extend(self._build_wal_frame(v3_frames[0][0], 0, wal_salt, v3_frames[0][1]))
            raw_wal.extend(stale_frame)
            raw_wal.extend(b"\x00" * 112)
            with open(wal_path, "wb") as f:
                f.write(raw_wal)

            db = WeChatDB.__new__(WeChatDB)
            touched = set()
            applied = db._merge_wal(dst, wal_path, key, 0, touched_pages=touched)
            # Must stop at commit boundary (len(v2_frames)), NOT skip past uncommitted/stale frames!
            self.assertEqual(applied, len(v2_frames))
            self.assertTrue(touched)

            conn = sqlite3.connect(dst)
            try:
                vals = [r[0] for r in conn.execute("SELECT val FROM items ORDER BY id").fetchall()]
            finally:
                conn.close()
            self.assertEqual(vals, ["v1", "v2_committed"])

            # Now simulate WeChat committing v3 into the same pre-allocated WAL file (replacing stale tail).
            raw_wal2 = bytearray(wal_hdr)
            for idx, (pgno, enc_p) in enumerate(v2_frames):
                commit = v2_pages if idx == len(v2_frames) - 1 else 0
                raw_wal2.extend(self._build_wal_frame(pgno, commit, wal_salt, enc_p))
            for idx, (pgno, enc_p) in enumerate(v3_frames):
                commit = v3_pages if idx == len(v3_frames) - 1 else 0
                raw_wal2.extend(self._build_wal_frame(pgno, commit, wal_salt, enc_p))
            raw_wal2.extend(b"\x00" * 112)
            with open(wal_path, "wb") as f:
                f.write(raw_wal2)

            applied2 = db._merge_wal(dst, wal_path, key, applied, touched_pages=touched)
            self.assertEqual(applied2, len(v2_frames) + len(v3_frames))
            conn = sqlite3.connect(dst)
            try:
                vals2 = [r[0] for r in conn.execute("SELECT val FROM items ORDER BY id").fetchall()]
            finally:
                conn.close()
            self.assertEqual(vals2, ["v1", "v2_committed", "v3_later"])

    def test_ephemeral_open_merges_padded_wal_and_delta_syncs_checkpoints(self):
        import struct

        key = bytes(range(20, 52))
        salt = bytes(range(70, 86))
        setup = "CREATE TABLE items(id INTEGER PRIMARY KEY, val TEXT);"
        v1_plain = self._make_reserved_sqlite_bytes(setup, [("INSERT INTO items VALUES(?,?)", (1, "base"))])
        v2_plain = self._make_reserved_sqlite_bytes(setup, [
            ("INSERT INTO items VALUES(?,?)", (1, "base")),
            ("INSERT INTO items VALUES(?,?)", (2, "in_wal")),
        ])
        v3_plain = self._make_reserved_sqlite_bytes(setup, [
            ("INSERT INTO items VALUES(?,?)", (1, "base")),
            ("INSERT INTO items VALUES(?,?)", (2, "in_wal")),
            ("INSERT INTO items VALUES(?,?)", (3, "after_checkpoint")),
        ])
        v1_enc = self._encrypt_sqlcipher_db(v1_plain, key, salt)
        v2_enc = self._encrypt_sqlcipher_db(v2_plain, key, salt)
        v3_enc = self._encrypt_sqlcipher_db(v3_plain, key, salt)

        wal_salt1 = b"\x01\x02\x03\x04\x05\x06\x07\x08"
        wal_salt2 = b"\x01\x02\x03\x05\x09\x0a\x0b\x0c"

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "db_storage", "message")
            workdir = os.path.join(tmp, "work")
            os.makedirs(src_dir, exist_ok=True)
            os.makedirs(workdir, exist_ok=True)
            src = os.path.join(src_dir, "message_0.db")
            wal = src + "-wal"
            rel = os.path.join("message", "message_0.db")

            with open(src, "wb") as f:
                f.write(v1_enc)
            v2_pages = len(v2_enc) // PAGE_SZ
            wal_hdr1 = b"\x37\x7f\x06\x82" + struct.pack(">III", 3007000, PAGE_SZ, 1) + wal_salt1 + (b"\x00" * 8)
            raw_wal = bytearray(wal_hdr1)
            for p in range(1, v2_pages + 1):
                commit = v2_pages if p == v2_pages else 0
                raw_wal.extend(self._build_wal_frame(p, commit, wal_salt1, v2_enc[(p - 1) * PAGE_SZ: p * PAGE_SZ]))
            raw_wal.extend(b"\x00" * 112)  # 4 MiB WCDB style non-aligned trailing padding
            with open(wal, "wb") as f:
                f.write(raw_wal)

            db = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
            db.workdir = workdir
            db._db_files = [(rel, src, len(v1_enc))]
            db._keys = {rel: key}
            db._ensure_ephemeral_state()

            full_decrypt_calls = 0
            delta_sync_calls = 0
            orig_decrypt = db._decrypt_file
            orig_sync = db._sync_decrypted_file

            def count_decrypt(*args, **kwargs):
                nonlocal full_decrypt_calls
                full_decrypt_calls += 1
                return orig_decrypt(*args, **kwargs)

            def count_sync(*args, **kwargs):
                nonlocal delta_sync_calls
                delta_sync_calls += 1
                return orig_sync(*args, **kwargs)

            db._decrypt_file = count_decrypt
            db._sync_decrypted_file = count_sync

            # 1) First open: single full decrypt + 112B-padded WAL merge (no fallback!).
            conn1 = db._open(rel)
            try:
                vals1 = [r[0] for r in conn1.execute("SELECT val FROM items ORDER BY id").fetchall()]
            finally:
                conn1.close()
            self.assertEqual(vals1, ["base", "in_wal"])
            self.assertEqual(full_decrypt_calls, 1)
            self.assertEqual(delta_sync_calls, 0)

            # 2) Simulate WeChat checkpoint writing v3 into main file and advancing WAL salt.
            with open(src, "wb") as f:
                f.write(v3_enc)
            new_mtime = os.path.getmtime(src) + 5.0
            os.utime(src, (new_mtime, new_mtime))
            wal_hdr2 = b"\x37\x7f\x06\x82" + struct.pack(">III", 3007000, PAGE_SZ, 2) + wal_salt2 + (b"\x00" * 8)
            with open(wal, "wb") as f:
                f.write(wal_hdr2 + (b"\x00" * 112))
            os.utime(wal, (new_mtime, new_mtime))

            conn2 = db._open(rel)
            try:
                vals2 = [r[0] for r in conn2.execute("SELECT val FROM items ORDER BY id").fetchall()]
            finally:
                conn2.close()
            self.assertEqual(vals2, ["base", "in_wal", "after_checkpoint"])
            self.assertEqual(full_decrypt_calls, 1)
            self.assertEqual(delta_sync_calls, 1)

    def test_sync_decrypted_file_only_updates_changed_and_dirty_pages(self):
        key = bytes(range(30, 62))
        pages = [os.urandom(PAGE_SZ) for _ in range(5)]
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src.db")
            dst = os.path.join(tmp, "dst.db")
            with open(src, "wb") as f:
                f.write(b"".join(pages))
            db = WeChatDB.__new__(WeChatDB)
            tags = bytearray()
            db._decrypt_file(src, dst, key, page_tags_out=tags)
            self.assertEqual(len(tags), 5 * 16)

            # Mutate only page 3 in encrypted source; mark page 2 as WAL-dirty.
            pages[2] = os.urandom(PAGE_SZ)
            with open(src, "wb") as f:
                f.write(b"".join(pages))
            new_tags, updated = db._sync_decrypted_file(src, dst, key, tags, dirty_pages={2})
            self.assertEqual(updated, 2)
            self.assertEqual(len(new_tags), 5 * 16)
            expected = b"".join(_decrypt_page(key, p, idx) for idx, p in enumerate(pages, 1))
            with open(dst, "rb") as f:
                self.assertEqual(f.read(), expected)

    def test_extract_keys_stops_early_when_required_rels_found(self):
        db = WeChatDB.__new__(WeChatDB)
        db._db_files = [
            ("contact/contact.db", "c", 1),
            ("message/message_0.db", "m0", 1),
            ("sns/sns.db", "s", 1),
        ]
        db._find_weixin_pids = lambda: [1001, 1002, 1003]
        scanned = []

        def fake_extract(pid, _tested, required_rels=None):
            scanned.append((pid, set(required_rels) if required_rels is not None else None))
            return {"contact/contact.db": b"k1", "message/message_0.db": b"k2"}

        db._extract_keys_pid = fake_extract
        keys = db.extract_keys(required_rels=["contact/contact.db", "message/message_0.db"])
        self.assertEqual(len(scanned), 1)
        self.assertEqual(scanned[0][0], 1001)
        self.assertEqual(set(keys), {"contact/contact.db", "message/message_0.db"})

    def test_ephemeral_latest_messages_fast_skips_older_untouched_shard_and_unchanged_polls(self):
        from vendor.wechat4_db import _md5_hex

        with tempfile.TemporaryDirectory() as tmp:
            old_path = os.path.join(tmp, "message_0.db")
            new_path = os.path.join(tmp, "message_1.db")
            table = "Msg_" + _md5_hex(b"room@chatroom")
            for p, ct, seq, body in (
                (old_path, 1_700_000_000, 10, "old"),
                (new_path, 1_700_010_000, 20, "wxid_a:\nnew"),
            ):
                c = sqlite3.connect(p)
                c.execute(
                    f"CREATE TABLE {table}(local_id INT, local_type INT, real_sender_id INT, "
                    "create_time INT, message_content TEXT, source BLOB, packed_info_data BLOB, "
                    "compress_content BLOB, server_id INT, sort_seq INT)"
                )
                c.execute(
                    f"INSERT INTO {table} VALUES(1,1,7,?,?,NULL,NULL,NULL,1,?)",
                    (ct, body, seq),
                )
                c.commit()
                c.close()
            os.utime(old_path, (1_700_000_100, 1_700_000_100))
            os.utime(new_path, (1_700_010_100, 1_700_010_100))

            db = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
            db._db_files = [
                ("message/message_0.db", old_path, os.path.getsize(old_path)),
                ("message/message_1.db", new_path, os.path.getsize(new_path)),
            ]
            db._message_dbs = lambda: ["message/message_0.db", "message/message_1.db"]
            db._ensure_ephemeral_state()
            opened = []

            def fake_open(rel):
                opened.append(rel)
                path = old_path if rel.endswith("0.db") else new_path
                conn = sqlite3.connect(path)
                conn.row_factory = sqlite3.Row
                return conn

            db._open = fake_open
            rows = db.get_latest_messages_fast("room@chatroom", limit=10)
            self.assertEqual([r["sort_seq"] for r in rows], [20])
            self.assertEqual(opened, ["message/message_1.db"])

            # Subsequent live poll with no file changes opens zero shards!
            opened.clear()
            batch = db.get_new_messages_batch({"room@chatroom": 20})
            self.assertEqual(batch, {"room@chatroom": []})
            self.assertEqual(opened, [])

    def test_appmsg_xml_parses_quotes_links_files_and_filters_junk_in_text_only(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE Msg_test(local_id INT, local_type INT, real_sender_id INT, "
            "create_time INT, message_content TEXT, source BLOB, packed_info_data BLOB, "
            "compress_content BLOB, server_id INT, sort_seq INT)"
        )
        conn.execute("CREATE INDEX Msg_test_SORTSEQ ON Msg_test(sort_seq)")
        quote_xml = (
            "wxid_alice:\n<msg><appmsg><type>57</type><title>同意今晚发版</title>"
            "<refermsg><displayname>张三</displayname><content>8点上线行吗</content></refermsg>"
            "</appmsg></msg>"
        )
        link_xml = (
            "wxid_bob:\n<msg><appmsg><type>5</type><title><![CDATA[GitHub 发布指南]]></title>"
            "<url>https://github.com/example/repo</url></appmsg></msg>"
        )
        file_xml = (
            "wxid_carol:\n<msg><appmsg><type>6</type><title>报价单.xlsx</title>"
            "<appattach><totallen>1048576</totallen></appattach></appmsg></msg>"
        )
        mini_xml = (
            "wxid_dave:\n<msg><appmsg><type>33</type><title>周报收集表</title>"
            "<sourcedisplayname>腾讯文档</sourcedisplayname></appmsg></msg>"
        )
        redpacket_xml = (
            "wxid_eve:\n<msg><appmsg><type>2001</type><title>恭喜发财</title></appmsg></msg>"
        )
        conn.executemany(
            "INSERT INTO Msg_test VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                (1, (57 << 32) | 49, 7, 150, quote_xml, None, None, None, 1, 150_000),
                (2, 49, 8, 160, link_xml, None, None, None, 2, 160_000),
                (3, (6 << 32) | 49, 9, 170, file_xml, None, None, None, 3, 170_000),
                (4, 49, 10, 180, mini_xml, None, None, None, 4, 180_000),
                (5, 49, 11, 190, redpacket_xml, None, None, None, 5, 190_000),
            ],
        )
        db = WeChatDB.__new__(WeChatDB)
        db._run_msg_query = lambda _user, build: build([(conn, "Msg_test")])
        db._sender_id_index = lambda: {}
        try:
            rows = db.get_messages_in_range("room@chatroom", 100, 200, text_only=True)
        finally:
            conn.close()

        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["sender_username"], "wxid_alice")
        self.assertEqual(rows[0]["type"], "引用回复")
        self.assertEqual(rows[0]["content"], "同意今晚发版 [引用 张三: 8点上线行吗]")
        self.assertEqual(rows[1]["type"], "链接")
        self.assertIn("https://github.com/example/repo", rows[1]["content"])
        self.assertEqual(rows[2]["type"], "文件")
        self.assertEqual(rows[2]["content"], "[文件] 报价单.xlsx (1.0 MB)")
        self.assertEqual(rows[3]["type"], "小程序")
        self.assertEqual(rows[3]["content"], "[小程序·腾讯文档] 周报收集表")

        # Live reader also accepts parsed rich text types.
        reader = WeChat4Reader()
        reader.db = type("FakeDB", (), {
            "wxid": "wxid_self",
            "get_group_members": lambda self, _g: [{"username": "wxid_alice", "display_name": "Alice", "nick_name": ""}],
            "get_nicknames": lambda self, _u: {},
        })()
        live = reader._convert_live_rows("room@chatroom", "研发群", 0, [rows[0], rows[2]])
        self.assertEqual(len(live["messages"]), 2)
        self.assertEqual(live["messages"][0].msg_type, "quote")
        self.assertEqual(live["messages"][1].msg_type, "file")

    def test_private_chats_filters_system_sessions_and_resolves_peer_nickname(self):
        class FakeDB:
            wxid = "wxid_self"

            def get_groups(self, include_members=False):
                return [{"username": "g1@chatroom", "name": "研发群", "member_count": 5}]

            def get_sessions(self, limit=100):
                return [
                    {"username": "g1@chatroom"},
                    {"username": "gh_official_123"},
                    {"username": "weixin"},
                    {"username": "wxid_friend_a"},
                ]

            def get_nicknames(self, users):
                return {"wxid_friend_a": "老朋友A"}

            def get_group_members(self, _g):
                return []

            def get_self_info(self):
                return {"username": "wxid_self", "nick_name": "我自己"}

        reader = WeChat4Reader()
        reader.db = FakeDB()
        only_groups = reader.groups(include_private=False)
        self.assertEqual([g["id"] for g in only_groups], ["g1@chatroom"])

        with_private = reader.groups(include_private=True)
        self.assertEqual([g["id"] for g in with_private], ["g1@chatroom", "wxid_friend_a"])
        self.assertTrue(with_private[1]["is_private"])
        self.assertEqual(with_private[1]["name"], "老朋友A")

        dm_msg = reader._convert("wxid_friend_a", "老朋友A", {
            "local_id": 1, "sort_seq": 10, "type": "文本", "sender_id": 99,
            "sender_username": "", "create_time": 1789689600, "content": "周末见",
        })
        self.assertEqual(dm_msg.sender_nickname, "老朋友A")

    def test_convert_hardens_malformed_ids_bytes_nulls_and_oversized_messages(self):
        class MinimalDB:
            wxid = "wxid_self"
            def get_group_members(self, _g):
                return []
            def get_nickname(self, _u):
                return ""
            def get_self_info(self):
                return {"username": "wxid_self", "nick_name": "我"}

        reader = WeChat4Reader()
        reader.db = MinimalDB()
        huge_bytes = ("超长日志内容\x00" * 10000).encode("utf-8")
        msg = reader._convert("room@chatroom", "研发群", {
            "local_id": "bad-id",
            "sort_seq": "corrupt-seq",
            "type": "文本",
            "sender_id": 0,
            "sender_username": "wxid_u1",
            "create_time": "invalid-ts",
            "content": huge_bytes,
        })
        self.assertEqual(msg.id, 0)
        self.assertNotIn("\x00", msg.content)
        self.assertLessEqual(len(msg.content), 32_768)
        self.assertTrue(msg.content.endswith("…（单条过长已截断）"))

    def test_read_range_retries_transient_sqlite_lock_and_surfaces_friendly_error(self):
        attempts = {"n": 0}

        class FlakyLockDB:
            wxid = "wxid_self"

            def get_messages_in_range(self, *_args, **_kwargs):
                attempts["n"] += 1
                if attempts["n"] < 2:
                    raise sqlite3.OperationalError("database is locked")
                return [{
                    "local_id": 1, "sort_seq": 1, "type": "文本", "sender_id": 0,
                    "sender_username": "wxid_u1", "create_time": 1789689600, "content": "恢复读取成功",
                }]

            def get_group_members(self, _g):
                return [{"username": "wxid_u1", "display_name": "张三", "nick_name": "张三"}]

            def get_nicknames(self, _u):
                return {}

            def get_self_info(self):
                return {"username": "wxid_self", "nick_name": "我"}

        reader = WeChat4Reader()
        reader.db = FlakyLockDB()
        with patch("listeners.wechat4_reader.time.sleep"):
            msgs = reader.read_range("room@chatroom", "研发群", datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59))
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].content, "恢复读取成功")

        class AlwaysLockedDB(FlakyLockDB):
            def get_messages_in_range(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("database is locked")

        reader.db = AlwaysLockedDB()
        with patch("listeners.wechat4_reader.time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "短暂锁库"):
                reader.read_range("room@chatroom", "研发群", datetime(2026, 9, 17, 0, 0), datetime(2026, 9, 17, 23, 59))

    def test_v112_private_chat_tolerates_unkeyed_message_resource_and_per_shard_invalidate(self):
        from pathlib import Path

        # 1. Private chat row conversion never crashes when message_resource.db was skipped by early-stop scan.
        with tempfile.TemporaryDirectory() as tmp:
            db = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
            db.workdir = tmp
            db._db_files = [("message/message_resource.db", os.path.join(tmp, "message_resource.db"), 0)]
            db._keys = {}
            db._sender_id_cache = None
            row = {
                "local_id": 1, "server_id": 100, "local_type": 1,
                "real_sender_id": 42, "create_time": 1789689600,
                "message_content": "私聊你好", "sort_seq": 10,
            }
            converted = db._msg_row_to_dict(row, user="wxid_friend_a")
            self.assertEqual(converted["content"], "私聊你好")
            self.assertEqual(converted["sender_username"], "")

            # Non-numeric real_sender_id in private chat also never raises ValueError.
            bad_row = dict(row, real_sender_id="not_a_number")
            converted_bad = db._msg_row_to_dict(bad_row, user="wxid_friend_a")
            self.assertEqual(converted_bad["sender_username"], "")

            # 2. Per-shard _invalidate_cache(rel) drops only the target shard, preserving unaffected shards.
            db._ensure_ephemeral_state()
            rel_a = os.path.join("message", "message_0.db")
            rel_b = os.path.join("message", "message_1.db")
            dst_a = os.path.join(tmp, rel_a.replace(os.sep, "__"))
            dst_b = os.path.join(tmp, rel_b.replace(os.sep, "__"))
            Path(dst_a).write_bytes(b"a")
            Path(dst_a + ".stamp").write_text("4,1,1,0,0,0,", encoding="ascii")
            Path(dst_b).write_bytes(b"b")
            Path(dst_b + ".stamp").write_text("4,1,1,0,0,0,", encoding="ascii")
            db._page_tags[rel_a] = bytearray(16)
            db._page_tags[rel_b] = bytearray(16)
            db._invalidate_cache(rel_a)
            self.assertFalse(os.path.exists(dst_a))
            self.assertNotIn(rel_a, db._page_tags)
            self.assertTrue(os.path.exists(dst_b))
            self.assertIn(rel_b, db._page_tags)

            # 3. _pick_column exact-match fast path & non-raising _protobuf_fields on malformed input.
            self.assertEqual(WeChatDB._pick_column({"local_id", "sort_seq"}, "sort_seq"), "sort_seq")
            self.assertEqual(WeChatDB._pick_column({"sortSeq"}, "sort_seq"), "sortSeq")
            from vendor.wechat4_db import _protobuf_fields
            self.assertEqual(_protobuf_fields(b"\x0a\xff"), [])
            self.assertEqual(_protobuf_fields(b""), [])

    def test_v112_wave16_shard_rwlock_tracked_conn_and_table_routing_cache(self):
        import threading
        from listeners.wechat4_reader import _ShardRWLock, _TrackedShardConnection

        # 1. _ShardRWLock allows concurrent readers and blocks writers until all readers release.
        rw = _ShardRWLock()
        rw.acquire_read()
        rw.acquire_read()
        writer_entered = threading.Event()

        def _writer():
            rw.acquire_write()
            writer_entered.set()
            rw.release_write()

        t = threading.Thread(target=_writer, daemon=True)
        t.start()
        self.assertFalse(writer_entered.wait(0.03))
        rw.release_read()
        self.assertFalse(writer_entered.wait(0.03))
        rw.release_read()
        self.assertTrue(writer_entered.wait(1.0))
        t.join(timeout=1.0)

        # 2. _TrackedShardConnection releases read lock on close() idempotently.
        rw.acquire_read()
        conn = sqlite3.connect(":memory:", factory=_TrackedShardConnection)
        conn.attach_shard_rwlock(rw)
        conn.close()
        conn.close()  # idempotent second close must not underflow
        rw.acquire_write()
        rw.release_write()

        # 3. EphemeralWeChatDB._shard_has_msg_table caches known Msg_* tables per generation.
        db = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
        db._ensure_ephemeral_state()
        gen = (100, 4096, 0, 0, b"")
        db._source_generation = lambda _rel: (*gen, 1.0, 0.0)
        db._shard_tables_cache["message/message_0.db"] = (gen, frozenset({"Msg_aaa"}))
        self.assertTrue(db._shard_has_msg_table("message/message_0.db", "Msg_aaa"))
        self.assertFalse(db._shard_has_msg_table("message/message_0.db", "Msg_bbb"))
        # Generation change invalidates cached table routing automatically.
        db._source_generation = lambda _rel: (101, 4096, 0, 0, b"")
        self.assertIsNone(db._shard_has_msg_table("message/message_0.db", "Msg_aaa"))

        # 4. Wave 21: _message_projection(include_media_cols=False) skips bulky source/packed_info_data columns.
        mconn = sqlite3.connect(":memory:")
        mconn.execute(
            "CREATE TABLE Msg_demo (local_id INT, local_type INT, real_sender_id INT, "
            "create_time INT, message_content TEXT, source TEXT, packed_info_data BLOB, "
            "compress_content BLOB, server_id INT, sort_seq INT)"
        )
        proj_lean = WeChatDB._message_projection(mconn, "Msg_demo", include_media_cols=False)
        proj_full = WeChatDB._message_projection(mconn, "Msg_demo", include_media_cols=True)
        mconn.close()
        self.assertIn("NULL AS source", proj_lean)
        self.assertIn("NULL AS packed_info_data", proj_lean)
        self.assertIn('"source" AS source', proj_full)
        self.assertIn('"packed_info_data" AS packed_info_data', proj_full)

    def test_v114_wave24_appmsg_refermsg_str_compress_48b_wal_and_rwlock_fastpath(self):
        import shutil
        import struct
        from vendor.wechat4_db import RESERVE_SZ, _parse_appmsg_xml, _verify_enc_key

        # 1. Group <refermsg><content> with wxid_xxx:\n<msg><appmsg>... extracts nested title instead of leaking XML.
        quoted_appmsg = (
            "<msg><appmsg><title>收到，已确认</title><type>57</type>"
            "<refermsg><displayname>李四</displayname>"
            "<content>wxid_lisi_123:\n&lt;msg&gt;&lt;appmsg&gt;&lt;title&gt;发版检查清单.pdf&lt;/title&gt;"
            "&lt;type&gt;6&lt;/type&gt;&lt;/appmsg&gt;&lt;/msg&gt;</content></refermsg></appmsg></msg>"
        )
        mtype, mtext = _parse_appmsg_xml(quoted_appmsg)
        self.assertEqual(mtype, "引用回复")
        self.assertIn("发版检查清单.pdf", mtext)
        self.assertNotIn("wxid_lisi_123", mtext)
        self.assertNotIn("<appmsg>", mtext)

        # 2. _msg_row_to_dict accepts str compress_content (not only bytes).
        db_stub = WeChatDB.__new__(WeChatDB)
        row = {
            "local_id": 1, "server_id": 1, "local_type": 49, "real_sender_id": 3,
            "create_time": 1700000000, "message_content": "",
            "compress_content": "<msg><appmsg><title>设计文档.docx</title><type>6</type><appattach><totallen>2048</totallen></appattach></appmsg></msg>",
            "sort_seq": 1700000000000,
        }
        parsed = db_stub._msg_row_to_dict(row, user="g1@chatroom")
        self.assertEqual(parsed["type"], "文件")
        self.assertIn("设计文档.docx", parsed["content"])

        # 3. _merge_wal validates 48B-key Page-1 frame using SQLite page size [16:18]=0x1000 & version [18:20] in (1,2).
        raw_key = bytes(range(20, 52))
        salt = bytes(range(60, 76))
        key48 = raw_key + salt
        setup = "CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);"
        v1_plain = self._make_reserved_sqlite_bytes(setup, [("INSERT INTO t VALUES(?,?)", (1, "a"))])
        v2_plain = self._make_reserved_sqlite_bytes(setup, [("INSERT INTO t VALUES(?,?)", (1, "a")), ("INSERT INTO t VALUES(?,?)", (2, "b"))])
        # Build 48B plaintext-header encrypted page 1 + normal pages.
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        def _enc48(plain_bytes: bytes) -> bytes:
            out = bytearray()
            total = len(plain_bytes) // PAGE_SZ
            for idx in range(total):
                p = plain_bytes[idx * PAGE_SZ:(idx + 1) * PAGE_SZ]
                iv = bytes([(idx + 7) & 0xFF] * 16)
                enc_obj = Cipher(algorithms.AES(raw_key), modes.CBC(iv)).encryptor()
                if idx == 0:
                    ct = enc_obj.update(p[16:PAGE_SZ - RESERVE_SZ]) + enc_obj.finalize()
                    out.extend(p[:16] + ct + iv + (b"\x00" * (RESERVE_SZ - 16)))
                else:
                    ct = enc_obj.update(p[:PAGE_SZ - RESERVE_SZ]) + enc_obj.finalize()
                    out.extend(ct + iv + (b"\x00" * (RESERVE_SZ - 16)))
            return bytes(out)

        v2_enc48 = _enc48(v2_plain)
        wal_salt = b"\xaa\xbb\xcc\xdd\x11\x22\x33\x44"
        wal_hdr = b"\x37\x7f\x06\x82" + struct.pack(">III", 3007000, PAGE_SZ, 1) + wal_salt + (b"\x00" * 8)
        n_pages = len(v2_enc48) // PAGE_SZ
        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, "d48.db")
            wal = os.path.join(tmp, "src48.db-wal")
            with open(dst, "wb") as f:
                f.write(v1_plain)
            raw_wal = bytearray(wal_hdr)
            for pno in range(1, n_pages + 1):
                commit = n_pages if pno == n_pages else 0
                raw_wal.extend(self._build_wal_frame(pno, commit, wal_salt, v2_enc48[(pno - 1) * PAGE_SZ:pno * PAGE_SZ]))
            with open(wal, "wb") as f:
                f.write(raw_wal)
            applied = db_stub._merge_wal(dst, wal, key48, 0)
            self.assertEqual(applied, n_pages)
            conn = sqlite3.connect(dst)
            try:
                vals = [r[0] for r in conn.execute("SELECT v FROM t ORDER BY id").fetchall()]
            finally:
                conn.close()
            self.assertEqual(vals, ["a", "b"])

        # 4. _open() fast-path must NOT leak _ShardRWLock on non-OSError (e.g. KeyError).
        edb = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
        edb._ensure_ephemeral_state()
        edb.workdir = tempfile.mkdtemp(prefix="wx-rw-test-")
        try:
            rel = os.path.join("message", "message_0.db")
            dst_path = os.path.join(edb.workdir, rel.replace(os.sep, "__"))
            with open(dst_path, "wb") as f:
                f.write(b"x")
            edb._keys = {rel: raw_key}
            edb._db_files = [(rel, dst_path, 1)]
            edb._stamp_cache[rel] = ((1, 1, 0, 0, b""), 0)
            def _boom(_r):
                raise KeyError("missing")
            edb._source_generation = _boom
            with self.assertRaises(KeyError):
                edb._open(rel)
            # If read lock leaked, acquire_write would deadlock forever!
            rw = edb._shard_rwlock(rel)
            rw.acquire_write()
            rw.release_write()
        finally:
            shutil.rmtree(edb.workdir, ignore_errors=True)

    def test_v115_wave29_prefix_first_sender_finder_appmsg_wal_cksum_and_zstd_stream(self):
        import struct
        from vendor.wechat4_db import _parse_appmsg_xml, _zstd_decompress

        # 1. Embedded username:\n prefix overrides real_sender_id in (2, 3) so shard-local IDs never misattribute to self.
        db_stub = WeChatDB.__new__(WeChatDB)
        db_stub.account = "wxid_me"
        row_other = {
            "local_id": 10, "server_id": 10, "local_type": 1, "real_sender_id": 3,
            "create_time": 1700000000, "message_content": "wxid_bob:\n你好大家",
            "compress_content": None, "sort_seq": 1700000000000,
        }
        parsed_other = db_stub._msg_row_to_dict(row_other, user="g1@chatroom")
        self.assertFalse(parsed_other["is_self"])
        self.assertEqual(parsed_other["sender_username"], "wxid_bob")
        self.assertEqual(parsed_other["content"], "你好大家")

        # 2. AppMsg type=51 <finderFeed>, type=63 <finderLive>, type=53 群接龙, type=74 文件上传.
        finder_xml = "<msg><appmsg><type>51</type><finderFeed><nickname>极客频道</nickname><desc>深入解析 SQLite WAL</desc></finderFeed></appmsg></msg>"
        ft, fc = _parse_appmsg_xml(finder_xml)
        self.assertEqual(ft, "链接")
        self.assertIn("视频号·极客频道", fc)
        self.assertIn("SQLite WAL", fc)

        jielong_xml = "<msg><appmsg><type>53</type><title>#接龙\n周五聚餐报名\n1. 张三</title></appmsg></msg>"
        jt, jc = _parse_appmsg_xml(jielong_xml)
        self.assertEqual(jt, "文本")
        self.assertIn("#接龙", jc)

        # 3. _zstd_decompress recovers leading 256 KiB via stream_reader when uncompressed > 256 KiB.
        import zstandard as zstd_mod
        big_xml = "<msg><appmsg><type>19</type><title>合并转发记录</title><des>" + ("内容" * 100_000) + "</des></appmsg></msg>"
        compressed_big = zstd_mod.ZstdCompressor().compress(big_xml.encode("utf-8"))
        recovered = _zstd_decompress(zstd_mod, compressed_big)
        self.assertIsNotNone(recovered)
        self.assertIn("合并转发记录", recovered)

        # 4. _merge_wal enforces SQLite WAL cumulative checksum when header checksum is valid.
        key = bytes(range(10, 42))
        salt = bytes(range(50, 66))
        setup = "CREATE TABLE items(id INTEGER PRIMARY KEY, val TEXT);"
        v1_plain = self._make_reserved_sqlite_bytes(setup, [("INSERT INTO items VALUES(?,?)", (1, "v1"))])
        v2_plain = self._make_reserved_sqlite_bytes(setup, [("INSERT INTO items VALUES(?,?)", (1, "v1")), ("INSERT INTO items VALUES(?,?)", (2, "v2"))])
        v2_enc = self._encrypt_sqlcipher_db(v2_plain, key, salt)

        def _cksum_le(buf, s0, s1):
            for off in range(0, len(buf), 8):
                x0, x1 = struct.unpack_from("<II", buf, off)
                s0 = (s0 + x0 + s1) & 0xFFFFFFFF
                s1 = (s1 + x1 + s0) & 0xFFFFFFFF
            return s0, s1

        wal_salt = b"\x11\x22\x33\x44\x55\x66\x77\x88"
        hdr24 = b"\x37\x7f\x06\x82" + struct.pack(">III", 3007000, PAGE_SZ, 1) + wal_salt
        hs0, hs1 = _cksum_le(hdr24, 0, 0)
        wal_hdr = hdr24 + struct.pack(">II", hs0, hs1)
        n_pages = len(v2_enc) // PAGE_SZ
        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, "ck.db")
            wal = os.path.join(tmp, "src_ck.db-wal")
            with open(dst, "wb") as f:
                f.write(v1_plain)
            # Corrupt checksum on frame 1 -> must reject frame and apply 0 frames!
            raw_wal = bytearray(wal_hdr)
            bad_frame = struct.pack(">II", 1, n_pages) + wal_salt + struct.pack(">II", 0xDEADBEEF, 0xCAFEBABE) + v2_enc[:PAGE_SZ]
            raw_wal.extend(bad_frame)
            with open(wal, "wb") as f:
                f.write(raw_wal)
            applied_bad = db_stub._merge_wal(dst, wal, key, 0)
            self.assertEqual(applied_bad, 0)

    def test_v116_wave34_malformed_no_deadlock_convert_prefix_wal_salt_guard_and_closed_flag(self):
        import shutil
        import struct
        from listeners.wechat4_reader import EphemeralWeChatDB, WeChat4Reader, _ShardRWLock

        # 1. WeChat4Reader._convert honors explicit is_self=False + sender_username even when sender_id in (2, 3).
        class _MiniDB:
            wxid = "wxid_me"
            def get_self_info(self):
                return {"username": "wxid_me", "nick_name": "我自己"}
            def get_nickname(self, uid):
                return ""

        reader = WeChat4Reader()
        reader.db = _MiniDB()
        msg = reader._convert(
            "g1@chatroom", "研发群",
            {"local_id": 1, "sort_seq": 100, "create_time": 1700000000, "type": "文本",
             "sender_id": 3, "sender_username": "wxid_bob", "is_self": False, "content": "大家好"},
            members={"wxid_bob": "老王", "wxid_me": "我自己"},
        )
        self.assertEqual(msg.sender_nickname, "老王")
        self.assertEqual(msg.sender_id, "wxid_bob")

        # 2. _split_group_sender_prefix does NOT strip ordinary multi-line prefixes ("TODO:\n...", "2026-12-30:\n...").
        u1, b1 = WeChatDB._split_group_sender_prefix("TODO:\n1. 发版")
        self.assertEqual(u1, "")
        self.assertEqual(b1, "TODO:\n1. 发版")
        u2, b2 = WeChatDB._split_group_sender_prefix("2026-12-30:\n日报内容")
        self.assertEqual(u2, "")
        self.assertEqual(b2, "2026-12-30:\n日报内容")

        # 3. _run_msg_query closes connections BEFORE _invalidate_cache() -> zero self-deadlock on malformed!
        edb = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
        edb.workdir = tempfile.mkdtemp(prefix="wx_w34_")
        try:
            edb._ensure_ephemeral_state()
            edb._keys = {}
            rw = edb._shard_rwlock("message/message_0.db")
            closed_flag = {"closed": False}

            class _FakeTrackedConn:
                def close(self):
                    if not closed_flag["closed"]:
                        closed_flag["closed"] = True
                        rw.release_read()

            calls = {"n": 0}
            def fake_msg_conns(_user):
                calls["n"] += 1
                closed_flag["closed"] = False
                rw.acquire_read()
                return [(_FakeTrackedConn(), "Msg_test")]

            edb._msg_conns = fake_msg_conns
            def flaky_build(_tables):
                if calls["n"] == 1:
                    raise sqlite3.DatabaseError("database disk image is malformed")
                return ["recovered"]

            res = edb._run_msg_query("g1@chatroom", flaky_build)
            self.assertEqual(res, ["recovered"])
            self.assertEqual(calls["n"], 2)

            # 4. _closed=True makes _open() fail cleanly without touching super()._open().
            edb._closed = True
            with self.assertRaisesRegex(RuntimeError, "已关闭"):
                edb._open("message/message_0.db")
        finally:
            shutil.rmtree(edb.workdir, ignore_errors=True)

        # 5. _merge_wal aborts (returns -1) when from_frame > 0 but WAL salt changed (prevents frame skipping).
        key = bytes(range(10, 42))
        salt = bytes(range(50, 66))
        setup = "CREATE TABLE items(id INTEGER PRIMARY KEY, val TEXT);"
        v1_plain = self._make_reserved_sqlite_bytes(setup, [("INSERT INTO items VALUES(?,?)", (1, "v1"))])
        v1_enc = self._encrypt_sqlcipher_db(v1_plain, key, salt)
        wal_salt_old = b"\x11" * 8
        wal_salt_new = b"\x22" * 8
        wal_hdr = b"\x37\x7f\x06\x82" + struct.pack(">III", 3007000, PAGE_SZ, 1) + wal_salt_new + b"\x00" * 8
        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, "m.db")
            wal = os.path.join(tmp, "src_m.db-wal")
            with open(dst, "wb") as f:
                f.write(v1_plain)
            frame0_old_salt = struct.pack(">II", 1, 1) + wal_salt_old + b"\x00" * 8 + v1_enc[:PAGE_SZ]
            with open(wal, "wb") as f:
                f.write(wal_hdr + frame0_old_salt)
            db_stub = WeChatDB.__new__(WeChatDB)
            self.assertEqual(db_stub._merge_wal(dst, wal, key, 1), -1)

    def test_v117_wave39_wal_activity_refermsg_prefix_get_self_info_close_and_cache_guard(self):
        from pathlib import Path
        from listeners.wechat4_reader import WeChat4Reader
        from vendor.wechat4_db import _account_last_activity, _parse_appmsg_xml

        # 1. _account_last_activity considers .db-wal mtime (WCDB WAL writes before checkpoint).
        with tempfile.TemporaryDirectory() as tmp:
            stor = os.path.join(tmp, "db_storage", "message")
            os.makedirs(stor, exist_ok=True)
            db_f = os.path.join(stor, "message_0.db")
            wal_f = os.path.join(stor, "message_0.db-wal")
            Path(db_f).write_bytes(b"db")
            Path(wal_f).write_bytes(b"wal")
            os.utime(db_f, (1_700_000_000, 1_700_000_000))
            os.utime(wal_f, (1_700_090_000, 1_700_090_000))
            self.assertGreaterEqual(_account_last_activity(tmp), 1_700_089_999)

        # 2. _parse_appmsg_xml preserves prose labels ("TODO:\n...") inside quoted <refermsg>.
        xml_todo = (
            "<msg><appmsg><type>57</type><title>收到</title>"
            "<refermsg><displayname>张三</displayname><content>TODO:\n1. 发版检查</content></refermsg>"
            "</appmsg></msg>"
        )
        t_lbl, parsed = _parse_appmsg_xml(xml_todo)
        self.assertEqual(t_lbl, "引用回复")
        self.assertIn("TODO:", parsed)

        # 3. get_self_info closes conn even when _table_name raises.
        closed = {"n": 0}

        class _BoomConn:
            def close(self):
                closed["n"] += 1

        db_s = WeChatDB.__new__(WeChatDB)
        db_s._db_files = [("contact/contact.db", "contact.db", 100)]
        db_s._open = lambda _rel: _BoomConn()
        db_s._table_name = lambda *_a: (_ for _ in ()).throw(sqlite3.DatabaseError("malformed"))
        with self.assertRaises(sqlite3.DatabaseError):
            db_s.get_self_info()
        self.assertEqual(closed["n"], 1)

        # 4. WeChat4Reader._members does not pollute _member_cache if reader closed mid-query.
        reader = WeChat4Reader()

        class _RacingDB:
            def get_group_members(self, _gid):
                reader.db = None  # Simulate concurrent close() while contact.db query runs.
                return [{"username": "wxid_a", "display_name": "张三", "nick_name": "张三"}]

        reader.db = _RacingDB()
        res = reader._members("g1@chatroom")
        self.assertEqual(res.get("wxid_a"), "张三")
        self.assertEqual(reader._member_cache, {})

    def test_v118_wave43_range_index_case_cache_cleanup_live_media_skip_and_export_close(self):
        # 1. get_messages_in_range matches case-insensitive _SORTSEQ index & cleans ephemeral id(conn) cache key.
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE Msg_abcd(local_id INT, local_type INT, real_sender_id INT, "
            "create_time INT, message_content TEXT, source BLOB, packed_info_data BLOB, "
            "compress_content BLOB, server_id INT, sort_seq INT)"
        )
        conn.execute("CREATE INDEX msg_abcd_sortseq ON Msg_abcd(sort_seq)")
        conn.execute(
            "INSERT INTO Msg_abcd VALUES(?,?,?,?,?,?,?,?,?,?)",
            (1, 1, 77, 1789689600, "wxid_alice:\n测试消息", None, None, None, 1, 1789689600000),
        )
        db = WeChatDB.__new__(WeChatDB)
        db._run_msg_query = lambda _user, build: build([(conn, "Msg_abcd")])
        try:
            rows = db.get_messages_in_range("room@chatroom", 1789689500, 1789689700, text_only=True)
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sender_username"], "wxid_alice")
        self.assertEqual(getattr(db, "_group_sender_id_cache", {}), {})

        # 2. _group_sender_id_cache enforces upper bound (<=128) across many groups.
        db2 = WeChatDB.__new__(WeChatDB)
        for i in range(150):
            db2._msg_rows_to_dicts([], f"g{i}@chatroom")
        self.assertLessEqual(len(db2._group_sender_id_cache), 128)

        # 3. get_new_messages & get_new_messages_batch skip heavy media BLOB cols (include_media_cols=False).
        seen_flags = []
        db3 = WeChatDB.__new__(WeChatDB)

        def _fake_shard_rows(tables, sql_ext, params=(), order_ext="", per_shard_limit=None, strict=False, include_media_cols=True):
            seen_flags.append(include_media_cols)
            return []

        db3._shard_rows = _fake_shard_rows
        db3._run_msg_query = lambda _user, build: build([("c", "Msg_t")])
        db3._run_multi_msg_query = lambda clean, build: build({u: [("c", "Msg_t")] for u in clean})
        db3.get_new_messages("g1@chatroom", since_seq=0)
        db3.get_new_messages_batch({"g1@chatroom": 0})
        self.assertEqual(seen_flags, [False, False])

        # 4. export_history closes earlier shard connections when opening a later shard fails.
        closed = {"n": 0}

        class _OkConn:
            def execute(self, *_a):
                class _Cur:
                    def fetchall(self):
                        return []
                return _Cur()
            def close(self):
                closed["n"] += 1

        db4 = WeChatDB.__new__(WeChatDB)
        db4._build_md5_index = lambda: {}
        db4._nickname_index = lambda: {}
        db4.get_self_info = lambda: {"nick_name": "我"}
        db4._sender_id_index = lambda: {}
        db4._message_dbs = lambda: ["message/message_0.db", "message/message_1.db"]
        calls = {"n": 0}

        def _open_second_fails(rel):
            calls["n"] += 1
            if calls["n"] == 1:
                return _OkConn()
            raise sqlite3.DatabaseError("shard 1 busy")

        db4._open = _open_second_fails
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(sqlite3.DatabaseError):
                db4.export_history(os.path.join(tmp, "out"))
        self.assertEqual(closed["n"], 1)

    def test_v29_wave49_single_stat_latest_fast_wxid_private_chat_and_live_close_guard(self):
        from listeners.wechat4_reader import EphemeralWeChatDB, WeChat4Reader

        # 1. get_latest_messages_fast stats each shard only ONCE (no 3x redundant _source_generation calls).
        stat_calls = {"n": 0}
        edb = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
        edb._ensure_ephemeral_state()
        edb._message_dbs = lambda: ["message/message_0.db", "message/message_1.db"]

        def _count_gen(rel):
            stat_calls["n"] += 1
            t = 1_700_000_200.0 if "1" in rel else 1_700_000_100.0
            return (int(t * 1e9), 4096, 0, 0, b"", t, 0.0)

        edb._source_generation = _count_gen
        edb._open = lambda _rel: (_ for _ in ()).throw(RuntimeError("stop_open"))
        with self.assertRaisesRegex(RuntimeError, "stop_open"):
            edb.get_latest_messages_fast("g1@chatroom", limit=10)
        self.assertEqual(stat_calls["n"], 2)

        # 2. WeChat4Reader recognizes saved wxid_* private chats even before private_chats() is called
        #    and skips wasted chat_room contact.db queries in _members_for_rows & self_display_names.
        member_queries = {"n": 0}

        class _DMDB:
            wxid = "wxid_me"
            def get_group_members(self, _gid):
                member_queries["n"] += 1
                return []
            def get_self_info(self):
                return {"username": "wxid_me", "nick_name": "我自己"}
            def get_nickname(self, uid):
                return "老友张三" if uid == "wxid_friend99" else uid

        reader = WeChat4Reader()
        reader.db = _DMDB()
        self.assertEqual(reader._members_for_rows("wxid_friend99", [{"sender_username": "wxid_friend99"}]), {})
        self.assertEqual(reader.self_display_names("wxid_friend99"), ["我自己"])
        self.assertEqual(member_queries["n"], 0)
        msg = reader._convert(
            "wxid_friend99", "老友张三",
            {"local_id": 1, "sort_seq": 10, "create_time": 1789689600, "type": "文本", "content": "周末见"},
            members={},
        )
        self.assertEqual(msg.sender_nickname, "老友张三")

        # 3. _convert_live_rows does not pollute _live_seen if reader.close() ran concurrently.
        class _ClosingDB:
            wxid = "wxid_me"
            def get_group_members(self, _gid):
                reader.db = None
                return [{"username": "wxid_a", "display_name": "张三", "nick_name": "张三"}]
            def get_self_info(self):
                return {"username": "wxid_me", "nick_name": "我"}

        reader2 = WeChat4Reader()
        reader2.db = _ClosingDB()
        res = reader2._convert_live_rows("g1@chatroom", "研发群", 0, [])
        self.assertEqual(res["latest_seq"], 0)
        # Simulate concurrent close during live conversion of empty batch
        reader3 = WeChat4Reader()
        reader3.db = None
        reader3._convert_live_rows("g1@chatroom", "研发群", 5, [])
        self.assertEqual(reader3._live_seen, {})

    def test_v30_wave53_quoted_media_labels_and_unkeyed_rollover_shard_scan_cooldown(self):
        from pathlib import Path
        from vendor.wechat4_db import _parse_appmsg_xml

        # 1. Quoted image/voice/video/emoji AppMsg XML resolves to specific Chinese media tags.
        for inner_xml, expected_tag in (
            ("<msg><img md5='abc'/></msg>", "[图片]"),
            ("<msg><voicemsg voicelength='3000'/></msg>", "[语音]"),
            ("<msg><videomsg length='100'/></msg>", "[视频]"),
            ("<msg><emoji md5='def'/></msg>", "[动画表情]"),
        ):
            xml = (
                "<msg><appmsg><type>57</type><title>看看这个</title>"
                f"<refermsg><displayname>张三</displayname><content>{inner_xml}</content></refermsg>"
                "</appmsg></msg>"
            )
            lbl, text = _parse_appmsg_xml(xml)
            self.assertEqual(lbl, "引用回复")
            self.assertIn(expected_tag, text)

        # 2. _refresh_db_files throttles repeated memory scans when an unkeyed/unmaterialized shard persists.
        with tempfile.TemporaryDirectory() as tmp:
            msg_dir = Path(tmp) / "db_storage" / "message"
            msg_dir.mkdir(parents=True, exist_ok=True)
            m0 = msg_dir / "message_0.db"
            m1 = msg_dir / "message_1.db"
            m0.write_bytes(b"\x00" * 4096)
            m1.write_bytes(b"")  # brand-new 0-byte unmaterialized shard

            extract_calls = {"n": 0}
            db = WeChatDB.__new__(WeChatDB)
            db.account_dir = tmp
            db._db_files = [("message/message_0.db", str(m0), 4096)]
            db._keys = {"message/message_0.db": b"k" * 32}
            db._collect_db_files = lambda: [
                ("message/message_0.db", str(m0), 4096),
                ("message/message_1.db", str(m1), 0),
            ]
            db._key_works = lambda rel: rel == "message/message_0.db"
            db._save_keys = lambda: None

            def _fake_extract(required_rels=None):
                extract_calls["n"] += 1
                return {}

            db.extract_keys = _fake_extract
            db._refresh_db_files()
            db._refresh_db_files()
            db._refresh_db_files()
            self.assertEqual(extract_calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
