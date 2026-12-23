"""Comprehensive unit and integration test suite for WeChat-LocalMind (WeChat 4.x & 3.x CLI/MCP)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from wx_localmind.cli import main
from wx_localmind.config import AppConfig
from wx_localmind.constants import (
    EXIT_ENV_OR_PERM_ERROR,
    EXIT_POLICY_DENIED,
    EXIT_RESOURCE_NOT_FOUND,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    _resolve_default_app_support_dir,
)
from wx_localmind.crypto import (
    decrypt_sqlcipher_database,
    encrypt_sqlite_to_sqlcipher,
    encrypt_sqlite_wal_to_sqlcipher,
    extract_keys_from_memory_dump,
)
from wx_localmind.media import (
    WECHAT4_DAT_MIME_LOCKED,
    detect_and_decode_wechat_dat_image,
    encode_wechat4_dat_image,
)
from wx_localmind.protobuf_parser import (
    compress_zstd_bytes,
    decompress_zstd_or_raw,
    extract_media_path_from_blob,
    parse_protobuf_strings,
    parse_wechat_message_payload,
)
from wx_localmind.snapshot import make_ro_sqlite_uri, normalize_epoch_sec


def _md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest().lower()


def _encode_protobuf_field_string(field_num: int, val: str) -> bytes:
    raw = val.encode("utf-8")
    tag = (field_num << 3) | 2
    length = len(raw)
    # simple varint for length < 128
    return bytes([tag, length]) + raw


class TestWXLocalMindSuite(unittest.TestCase):
    """End-to-end tests covering SQLCipher 3/4, WeChat 4.x shards, 4-tier names, XML/zstd, .dat XOR, CLI & MCP."""

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="wx_localmind_test_"))
        self.wx_root = self.tmp_dir / "xwechat_files"
        self.acc_dir = self.wx_root / "wxid_me8888_e948"
        self.db_storage = self.acc_dir / "db_storage"
        self.contact_dir = self.db_storage / "contact"
        self.msg_dir = self.db_storage / "message"
        self.media_dir = self.acc_dir / "msg" / "attach"
        self.snapshot_dir = self.tmp_dir / "snapshot"
        self.config_path = self.tmp_dir / "config.json"

        for d in (self.contact_dir, self.msg_dir, self.media_dir, self.snapshot_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.key_contact = "11" * 32  # 64-hex key for contact.db
        self.key_msg0 = "22" * 32     # 64-hex key for message_0.db
        self.now_ts = int(time.time())

        self._build_wechat4_encrypted_fixture()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _build_wechat4_encrypted_fixture(self) -> None:
        """Create realistic WeChat 4.x `contact.db` and `message_0.db` encrypted with SQLCipher 4."""
        plain_contact = self.tmp_dir / "plain_contact.db"
        c_conn = sqlite3.connect(str(plain_contact))
        c_cur = c_conn.cursor()
        c_cur.executescript(
            """
            PRAGMA page_size = 4096;
            CREATE TABLE contact (
                id INTEGER PRIMARY KEY,
                username TEXT,
                nick_name TEXT,
                remark TEXT,
                alias TEXT
            );
            CREATE TABLE chatroom_member (
                room_id TEXT,
                member_id TEXT,
                display_name TEXT
            );
            """
        )
        # Contacts:
        # 1. Allowed work group: 10001@chatroom ("供应链核心群")
        # 2. Blocked life group: 99999@chatroom ("吃喝玩乐群")
        # 3. Private 1-on-1 contact: wxid_alice ("Alice私聊")
        # 4. Members with Tier 1 (remark), Tier 2 (group nick), Tier 3 (nick), Tier 4 (no record)
        contacts_data = [
            (1, "10001@chatroom", "供应链核心群", "核心供应链A群", ""),
            (2, "99999@chatroom", "吃喝玩乐群", "", ""),
            (3, "wxid_alice", "Alice_Nick", "李总监(采购)", "alice88"),
            (4, "wxid_bob", "Bob_Nick", "", "bob99"),
            (5, "wxid_charlie", "Charlie_Nick", "", ""),
            (6, "wxid_punct", ".", "", ""),
            (7, "wxid_me8888", "张工", "", "zhang_eng"),
        ]
        c_cur.executemany("INSERT INTO contact VALUES (?, ?, ?, ?, ?)", contacts_data)

        # Group members in 10001@chatroom:
        # - wxid_alice has remark "李总监(采购)" (Tier 1) and group nick "Alice群名片" -> should resolve to "李总监(采购)"
        # - wxid_bob has no remark, group nick "王经理-物流" (Tier 2) -> should resolve to "王经理-物流"
        # - wxid_charlie has no remark, no group nick, nick "Charlie_Nick" (Tier 3) -> should resolve to "Charlie_Nick"
        # - wxid_unknown9876 has no record anywhere (Tier 4) -> should resolve to "微信群友(9876)"
        members_data = [
            ("10001@chatroom", "wxid_alice", "Alice群名片"),
            ("10001@chatroom", "wxid_bob", "王经理-物流"),
            ("10001@chatroom", "wxid_charlie", ""),
            ("10001@chatroom", "wxid_punct", ""),
            ("10001@chatroom", "wxid_me8888", "张工"),
        ]
        c_cur.executemany("INSERT INTO chatroom_member VALUES (?, ?, ?)", members_data)
        c_conn.commit()
        c_conn.close()

        # Encrypt contact.db with SQLCipher 4
        encrypt_sqlite_to_sqlcipher(
            plain_contact,
            self.contact_dir / "contact.db",
            self.key_contact,
            cipher_version=4,
        )

        # Build message_0.db
        plain_msg0 = self.tmp_dir / "plain_message_0.db"
        m_conn = sqlite3.connect(str(plain_msg0))
        m_cur = m_conn.cursor()

        tbl_work = f"Msg_{_md5('10001@chatroom')}"
        tbl_blocked = f"Msg_{_md5('99999@chatroom')}"
        tbl_private = f"Msg_{_md5('wxid_alice')}"

        m_cur.executescript(
            f"""
            PRAGMA page_size = 4096;
            CREATE TABLE Name2Id (
                user_name TEXT
            );
            CREATE TABLE {tbl_work} (
                local_id INTEGER PRIMARY KEY,
                server_id INTEGER,
                local_type INTEGER,
                create_time INTEGER,
                real_sender_id INTEGER,
                is_send INTEGER,
                message_content TEXT,
                compress_content BLOB,
                packed_info_data BLOB
            );
            CREATE TABLE {tbl_blocked} (
                local_id INTEGER PRIMARY KEY,
                server_id INTEGER,
                local_type INTEGER,
                create_time INTEGER,
                real_sender_id INTEGER,
                is_send INTEGER,
                message_content TEXT,
                compress_content BLOB,
                packed_info_data BLOB
            );
            CREATE TABLE {tbl_private} (
                local_id INTEGER PRIMARY KEY,
                server_id INTEGER,
                local_type INTEGER,
                create_time INTEGER,
                real_sender_id INTEGER,
                is_send INTEGER,
                message_content TEXT,
                compress_content BLOB,
                packed_info_data BLOB
            );
            """
        )

        # Populate Name2Id (rowid 1..6)
        n2i_users = [
            ("wxid_alice",),      # rowid 1
            ("wxid_bob",),        # rowid 2
            ("wxid_charlie",),    # rowid 3
            ("wxid_unknown9876",),# rowid 4
            ("wxid_punct",),      # rowid 5
            ("wxid_me8888",),     # rowid 6
        ]
        m_cur.executemany("INSERT INTO Name2Id (user_name) VALUES (?)", n2i_users)

        # Create real media files in sandbox:
        # 1. XOR-encrypted .dat JPEG image (XOR key = 0x5A)
        raw_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
        xor_jpeg = bytes(b ^ 0x5A for b in raw_jpeg)
        (self.media_dir / "img_quote.dat").write_bytes(xor_jpeg)

        # 2. PDF document
        (self.media_dir / "Q4供应链报价单.pdf").write_bytes(b"%PDF-1.4 mock quote pdf content")

        # 3. Long voice file (.silk)
        (self.media_dir / "voice_15s.silk").write_bytes(b"\x02#!SILK_V3" + b"\x00" * 100)

        t0 = self.now_ts - 600
        quote_xml = (
            "<msg><appmsg appid=\"\" sdkver=\"0\">"
            "<title>确认同意该报价单，下午打款</title>"
            "<type>57</type>"
            "<refermsg>"
            "<type>1</type>"
            "<svrid>90001</svrid>"
            "<fromusr>wxid_alice</fromusr>"
            "<chatusr>wxid_alice</chatusr>"
            "<displayname>Alice</displayname>"
            "<content>wxid_alice:\n各位请核对最新 Q4 芯片报价单，单价下调 5%</content>"
            "</refermsg>"
            "</appmsg></msg>"
        )
        file_xml = (
            "<msg><appmsg><title>Q4供应链报价单.pdf</title><type>6</type>"
            "<appattach><totallen>31</totallen><fileext>pdf</fileext></appattach>"
            "</appmsg></msg>"
        )
        voice_xml = '<msg><voicemsg endflag="1" length="5120" voicelength="15000" /></msg>'
        revoke_xml = '<sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["Bob" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>'

        work_msgs = [
            # 1. Alice (Tier 1 Remark) sends initial text (server_id=90001)
            (1, 90001, 1, t0 + 10, 1, 0, "各位请核对最新 Q4 芯片报价单，单价下调 5%", None, None),
            # 2. Bob (Tier 2 Group Nick) replies quoting #1 (server_id=90002)
            (2, 90002, 49, t0 + 20, 2, 0, quote_xml, None, None),
            # 3. Charlie (Tier 3 Nick) mentions me with \u2005
            (
                3,
                90003,
                1,
                t0 + 30,
                3,
                0,
                "<msgsource><atuserlist>wxid_me8888</atuserlist></msgsource>",
                None,
                None,
            ),
            # Let's make #3 a normal text message with @张工\u2005
            # 4. Unknown member (Tier 4 fallback) sends ack noise
            (4, 90004, 1, t0 + 40, 4, 0, "收到", None, None),
            # 5. Punctuation nickname member sends ack noise
            (5, 90005, 1, t0 + 45, 5, 0, "好的！", None, None),
            # 6. Me (is_send=1) sends message
            (6, 90006, 1, t0 + 50, 6, 1, "我已经审阅完毕，马上安排财务。", None, None),
            # 7. Alice sends XOR .dat image
            (
                7,
                90007,
                3,
                t0 + 60,
                1,
                0,
                '<msg><img hdlength="22" length="22" /></msg>',
                None,
                _encode_protobuf_field_string(2, "attach/img_quote.dat"),
            ),
            # 8. Alice sends PDF attachment
            (
                8,
                90008,
                49,
                t0 + 70,
                1,
                0,
                file_xml,
                None,
                _encode_protobuf_field_string(2, "attach/Q4供应链报价单.pdf"),
            ),
            # 9. Bob sends 15s voice message
            (
                9,
                90009,
                34,
                t0 + 80,
                2,
                0,
                voice_xml,
                None,
                _encode_protobuf_field_string(2, "attach/voice_15s.silk"),
            ),
            # 10. Revoked message (must be 100% filtered out)
            (10, 90010, 10002, t0 + 90, 2, 0, revoke_xml, None, None),
        ]
        # Fix #3 to be text with @张工\u2005
        work_msgs[2] = (
            3,
            90003,
            1,
            t0 + 30,
            3,
            0,
            "@张工\u2005请确认一下交货排期",
            None,
            None,
        )

        m_cur.executemany(f"INSERT INTO {tbl_work} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", work_msgs)

        # Blocked group message
        m_cur.execute(
            f"INSERT INTO {tbl_blocked} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, 80001, 1, t0 + 55, 1, 0, "今晚去哪聚餐？", None, None),
        )

        # Private 1-on-1 message (must NEVER enter unified snapshot or be accessible)
        m_cur.execute(
            f"INSERT INTO {tbl_private} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, 70001, 1, t0 + 65, 1, 0, "这是私人绝密聊天记录，包含银行卡密码", None, None),
        )

        m_conn.commit()
        m_conn.close()

        encrypt_sqlite_to_sqlcipher(
            plain_msg0,
            self.msg_dir / "message_0.db",
            self.key_msg0,
            cipher_version=4,
        )

        # Save initial config
        cfg = AppConfig(
            filter_mode="blacklist",
            blacklist_chats=["99999@chatroom"],
            wx_data_dir=str(self.wx_root),
            snapshot_dir=str(self.snapshot_dir),
            db_keys={
                "contact.db": self.key_contact,
                "message_0.db": self.key_msg0,
            },
        )
        cfg.identity.name = "张工"
        cfg.identity.wxid = "wxid_me8888"
        cfg.save(self.config_path)

    def _run_cli(self, args: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        full_args = [*args, "--config", str(self.config_path)]
        with patch("sys.stdout", out_buf), patch("sys.stderr", err_buf):
            code = main(full_args)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_01_sqlcipher3_and_sqlcipher4_roundtrip(self) -> None:
        """Verify both SQLCipher 4 (WeChat 4.x) and SQLCipher 3 (WeChat 3.x) encryption & decryption."""
        plain = self.tmp_dir / "plain_contact.db"
        for ver in (4, 3):
            enc_file = self.tmp_dir / f"test_v{ver}.db"
            dec_file = self.tmp_dir / f"test_v{ver}_dec.sqlite"
            key_hex = "ab" * 32
            encrypt_sqlite_to_sqlcipher(plain, enc_file, key_hex, cipher_version=ver)
            res = decrypt_sqlcipher_database(enc_file, dec_file, [key_hex])
            self.assertEqual(res["cipher_version"], ver)
            conn = sqlite3.connect(str(dec_file))
            cnt = conn.execute("SELECT COUNT(*) FROM contact").fetchone()[0]
            conn.close()
            self.assertEqual(cnt, 7)

    def test_02_memory_dump_key_scanner(self) -> None:
        """Verify `extract_keys_from_memory_dump` finds raw 32B keys + 16B salt in memory dump."""
        contact_db = self.contact_dir / "contact.db"
        msg0_db = self.msg_dir / "message_0.db"
        salt_c = contact_db.read_bytes()[:16]
        salt_m = msg0_db.read_bytes()[:16]

        # Construct synthetic process memory dump containing binary key+salt and ASCII x'<hex>'
        fake_dump = (
            os.urandom(256)
            + bytes.fromhex(self.key_contact)
            + salt_c
            + os.urandom(128)
            + f"x'{self.key_msg0}{salt_m.hex()}'".encode("ascii")
            + os.urandom(256)
        )
        matched = extract_keys_from_memory_dump(fake_dump, [contact_db, msg0_db])
        self.assertEqual(matched.get("contact.db"), self.key_contact)
        self.assertEqual(matched.get("message_0.db"), self.key_msg0)

    def test_03_doctor_and_groups_listing(self) -> None:
        """Verify `doctor` and `groups` commands with policy filtering."""
        code, out, err = self._run_cli(["doctor", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS, err)
        doc = json.loads(out)
        self.assertTrue(doc["healthy"])
        self.assertEqual(doc["source_database"]["wxid"], "wxid_me8888")
        self.assertEqual(doc["source_database"]["key_verified_db_count"], 2)

        # List allowed groups (99999@chatroom should be hidden by default)
        code, out, err = self._run_cli(["groups", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS, err)
        grps = json.loads(out)["groups"]
        self.assertEqual(len(grps), 1)
        self.assertEqual(grps[0]["chat_id"], "10001@chatroom")
        self.assertEqual(grps[0]["group_name"], "核心供应链A群")

        # Include blocked groups
        code, out, _ = self._run_cli(["groups", "--include-blocked", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS)
        grps_all = json.loads(out)["groups"]
        self.assertEqual(len(grps_all), 2)

    def test_04_chat_scope_alias_and_policy_filtering(self) -> None:
        """Verify 1-on-1 direct chats (and alias lookup) work by default, and block/set-scope enforce Exit Code 3."""
        # 1. `chats` listing supports --type all | direct | group
        code_all, out_all, err_all = self._run_cli(["chats", "--type", "all", "--format", "json"])
        self.assertEqual(code_all, EXIT_SUCCESS, err_all)
        chats_all = json.loads(out_all)["chats"]
        self.assertEqual({c["chat_id"] for c in chats_all}, {"10001@chatroom", "wxid_alice"})

        code_dir, out_dir, err_dir = self._run_cli(["chats", "--type", "direct", "--format", "json"])
        self.assertEqual(code_dir, EXIT_SUCCESS, err_dir)
        chats_dir = json.loads(out_dir)["chats"]
        self.assertEqual(len(chats_dir), 1)
        self.assertEqual(chats_dir[0]["chat_id"], "wxid_alice")
        self.assertEqual(chats_dir[0]["chat_type"], "direct")
        self.assertEqual(chats_dir[0]["chat_name"], "李总监(采购)")

        code_grp, out_grp, err_grp = self._run_cli(["chats", "--type", "group", "--format", "json"])
        self.assertEqual(code_grp, EXIT_SUCCESS, err_grp)
        chats_grp = json.loads(out_grp)["chats"]
        self.assertEqual([c["chat_id"] for c in chats_grp], ["10001@chatroom"])

        # 2. Fetching 1-on-1 direct chat by wxid and by custom alias succeeds by default
        code_dm, out_dm, err_dm = self._run_cli(["fetch", "--chats", "wxid_alice", "--since", "24h", "--format", "json"])
        self.assertEqual(code_dm, EXIT_SUCCESS, err_dm)
        dm_payload = json.loads(out_dm)
        self.assertEqual(len(dm_payload["chats"]), 1)
        self.assertEqual(dm_payload["chats"][0]["chat_id"], "wxid_alice")
        self.assertEqual(dm_payload["chats"][0]["chat_type"], "direct")
        self.assertEqual(dm_payload["chats"][0]["messages"][0]["sender_name"], "李总监(采购)")
        self.assertIn("银行卡密码", dm_payload["chats"][0]["messages"][0]["text"])

        code_al, out_al, err_al = self._run_cli(["fetch", "--chats", "alice88", "--since", "24h", "--format", "json"])
        self.assertEqual(code_al, EXIT_SUCCESS, err_al)
        al_payload = json.loads(out_al)
        self.assertEqual(al_payload["chats"][0]["chat_id"], "wxid_alice")
        self.assertEqual(len(al_payload["chats"][0]["messages"]), 1)

        # 3. Blacklisted group is still blocked with CHAT_BLOCKED_BY_POLICY
        code, _, err = self._run_cli(["fetch", "--chats", "99999@chatroom", "--format", "json"])
        self.assertEqual(code, EXIT_POLICY_DENIED)
        err_json = json.loads(err)
        self.assertEqual(err_json["error_code"], "CHAT_BLOCKED_BY_POLICY")

        # 4. `config block wxid_alice` blocks both wxid_alice and its alias alice88
        code_blk, _, err_blk = self._run_cli(["config", "block", "wxid_alice"])
        self.assertEqual(code_blk, EXIT_SUCCESS, err_blk)

        code_b1, _, err_b1 = self._run_cli(["fetch", "--chats", "wxid_alice", "--format", "json"])
        self.assertEqual(code_b1, EXIT_POLICY_DENIED)
        self.assertEqual(json.loads(err_b1)["error_code"], "CHAT_BLOCKED_BY_POLICY")

        code_b2, _, err_b2 = self._run_cli(["fetch", "--chats", "alice88", "--format", "json"])
        self.assertEqual(code_b2, EXIT_POLICY_DENIED)
        self.assertEqual(json.loads(err_b2)["error_code"], "CHAT_BLOCKED_BY_POLICY")

        # 5. `config unblock wxid_alice` + `config set-scope groups` enforces CHAT_SCOPE_DENIED on direct chats
        self.assertEqual(self._run_cli(["config", "unblock", "wxid_alice"])[0], EXIT_SUCCESS)
        self.assertEqual(self._run_cli(["config", "set-scope", "groups"])[0], EXIT_SUCCESS)

        code_sc, _, err_sc = self._run_cli(["fetch", "--chats", "wxid_alice", "--format", "json"])
        self.assertEqual(code_sc, EXIT_POLICY_DENIED)
        self.assertEqual(json.loads(err_sc)["error_code"], "CHAT_SCOPE_DENIED")

    def test_05_fetch_4tier_names_quotes_mentions_and_revoked_filtering(self) -> None:
        """Verify full-account ALL_ALLOWED / ALL_GROUPS / ALL_DIRECT, 4-tier names, quotes, mentions, and revoked removal."""
        # ALL_ALLOWED returns both allowed group (10001@chatroom) and direct DM (wxid_alice)
        code, out, err = self._run_cli(["fetch", "--chats", "ALL_ALLOWED", "--since", "24h", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS, err)
        data = json.loads(out)
        self.assertEqual(len(data["chats"]), 2)
        by_cid = {c["chat_id"]: c for c in data["chats"]}
        self.assertIn("10001@chatroom", by_cid)
        self.assertIn("wxid_alice", by_cid)
        self.assertEqual(by_cid["wxid_alice"]["messages"][0]["sender_name"], "李总监(采购)")

        # ALL_DIRECT returns only 1-on-1 chats
        code_d, out_d, err_d = self._run_cli(["fetch", "--chats", "ALL_DIRECT", "--since", "24h", "--format", "json"])
        self.assertEqual(code_d, EXIT_SUCCESS, err_d)
        self.assertEqual([c["chat_id"] for c in json.loads(out_d)["chats"]], ["wxid_alice"])

        # ALL_GROUPS returns the 9 valid messages in 10001@chatroom
        code_g, out_g, err_g = self._run_cli(["fetch", "--chats", "ALL_GROUPS", "--since", "24h", "--format", "json"])
        self.assertEqual(code_g, EXIT_SUCCESS, err_g)
        data_g = json.loads(out_g)
        self.assertEqual(len(data_g["chats"]), 1)
        msgs = data_g["chats"][0]["messages"]

        # 10 raw rows in 10001@chatroom, minus 1 revoked (#10) = 9 valid messages
        self.assertEqual(len(msgs), 9)

        # Tier 1: Contact Remark ("李总监(采购)")
        self.assertEqual(msgs[0]["sender_name"], "李总监(采购)")
        # Tier 2: Group Nickname ("王经理-物流") + Quote reply to msg #1
        self.assertEqual(msgs[1]["sender_name"], "王经理-物流")
        self.assertIsNotNone(msgs[1]["reply_to"])
        self.assertEqual(msgs[1]["reply_to"]["msg_id"], msgs[0]["msg_id"])
        self.assertEqual(msgs[1]["reply_to"]["sender_name"], "李总监(采购)")
        self.assertIn("Q4 芯片报价单", msgs[1]["reply_to"]["text_snippet"])

        # Tier 3: Contact Nickname ("Charlie_Nick") + [@我(张工)] mention
        self.assertEqual(msgs[2]["sender_name"], "Charlie_Nick")
        self.assertTrue(msgs[2]["mentions_me"])
        self.assertIn("[@我(张工)]", msgs[2]["text"])

        # Tier 4: Unknown wxid fallback ("微信用户(9876)") + ack noise
        self.assertEqual(msgs[3]["sender_name"], "微信用户(9876)")
        self.assertTrue(msgs[3]["is_ack_noise"])

        # Punctuation name disambiguation (".(#unct)")
        self.assertEqual(msgs[4]["sender_name"], ".(#unct)")
        self.assertTrue(msgs[4]["is_ack_noise"])

        # Self identity ("我(张工)")
        self.assertEqual(msgs[5]["sender_name"], "我(张工)")
        self.assertTrue(msgs[5]["is_from_me"])

        # Verify Markdown rendering folds consecutive ack noise (#4 and #5) and marks 15s voice warning
        code_md, out_md, _ = self._run_cli(["fetch", "--chats", "ALL_GROUPS", "--since", "24h", "--format", "md"])
        self.assertEqual(code_md, EXIT_SUCCESS)
        self.assertIn("系统折叠:", out_md)
        self.assertIn("⚠️ 语音消息未转写: 15秒", out_md)
        self.assertNotIn("撤回了一条消息", out_md)

    def test_06_incremental_cursor_and_context_buffer(self) -> None:
        """Verify `--after-id` incremental cursor and preceding context buffer."""
        code, out, _ = self._run_cli(
            ["fetch", "--chats", "10001@chatroom", "--after-id", "5", "--context-buffer", "2", "--format", "json"]
        )
        self.assertEqual(code, EXIT_SUCCESS)
        chat = json.loads(out)["chats"][0]
        self.assertEqual(chat["context_buffer_count"], 2)
        self.assertEqual(chat["new_message_count"], 4)  # msgs 6, 7, 8, 9

        # Cursor reset fallback when after_id > global_latest_msg_id
        code, out, _ = self._run_cli(
            ["fetch", "--chats", "10001@chatroom", "--after-id", "999999", "--format", "json"]
        )
        self.assertEqual(code, EXIT_SUCCESS)
        meta = json.loads(out)["meta"]
        self.assertEqual(meta["query_mode"], "cursor_reset_fallback_24h")
        self.assertEqual(meta["warnings"][0]["code"], "CURSOR_RESET_FALLBACK")

    def test_07_export_media_and_dat_xor_image_decryption(self) -> None:
        """Verify `export-media` automatically decrypts WeChat `.dat` XOR image to `.jpg`, exports PDF, and supports 1-on-1 DMs."""
        # Look up blocked group's latest_msg_id dynamically and verify export is rejected with Exit Code 3
        code_grps, out_grps, err_grps = self._run_cli(["groups", "--include-blocked", "--format", "json"])
        self.assertEqual(code_grps, EXIT_SUCCESS, err_grps)
        blocked_grp = [g for g in json.loads(out_grps)["groups"] if g["chat_id"] == "99999@chatroom"][0]
        code_blk, _, _ = self._run_cli(["export-media", "--msg-ids", str(blocked_grp["latest_msg_id"]), "--format", "json"])
        self.assertEqual(code_blk, EXIT_POLICY_DENIED)

        # Dynamically look up the .dat image and PDF msg_ids in 10001@chatroom
        code_f, out_f, err_f = self._run_cli(["fetch", "--chats", "10001@chatroom", "--since", "24h", "--format", "json"])
        self.assertEqual(code_f, EXIT_SUCCESS, err_f)
        work_msgs = json.loads(out_f)["chats"][0]["messages"]
        img_msg_id = [m["msg_id"] for m in work_msgs if m.get("media") and m["media"]["media_type"] == "image"][0]
        pdf_msg_id = [m["msg_id"] for m in work_msgs if m.get("media") and m["media"]["media_type"] == "document"][0]

        code, out, err = self._run_cli(["export-media", "--msg-ids", f"{img_msg_id},{pdf_msg_id}", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS, err)
        exported = json.loads(out)["exported"]
        self.assertEqual(len(exported), 2)

        img_item = exported[0]
        self.assertEqual(img_item["media_type"], "image")
        self.assertEqual(img_item["mime_type"], "image/jpeg")
        self.assertEqual(img_item["xor_key_byte"], "0x5a")
        self.assertTrue(img_item["exported_path"].endswith(".jpg"))
        exported_bytes = Path(img_item["exported_path"]).read_bytes()
        self.assertTrue(exported_bytes.startswith(b"\xff\xd8\xff"))

        pdf_item = exported[1]
        self.assertEqual(pdf_item["media_type"], "document")
        self.assertTrue(pdf_item["exported_path"].endswith(".pdf"))

        # Add a PNG .dat image attachment to 1-on-1 DM (wxid_alice) and verify export-media works for direct chats
        raw_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x12\x34" * 12
        (self.media_dir / "dm_receipt.dat").write_bytes(bytes(b ^ 0x3C for b in raw_png))
        plain_msg0 = self.tmp_dir / "plain_message_0.db"
        tbl_private = f"Msg_{_md5('wxid_alice')}"
        m_conn = sqlite3.connect(str(plain_msg0))
        m_conn.execute(
            f"INSERT INTO {tbl_private} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                2,
                70002,
                3,
                self.now_ts - 50,
                1,
                0,
                '<msg><img hdlength="32" length="32" /></msg>',
                None,
                _encode_protobuf_field_string(2, "attach/dm_receipt.dat"),
            ),
        )
        m_conn.commit()
        m_conn.close()
        encrypt_sqlite_to_sqlcipher(plain_msg0, self.msg_dir / "message_0.db", self.key_msg0, cipher_version=4)

        code_dm, out_dm, err_dm = self._run_cli(["fetch", "--fresh", "--chats", "wxid_alice", "--since", "24h", "--format", "json"])
        self.assertEqual(code_dm, EXIT_SUCCESS, err_dm)
        dm_msgs = json.loads(out_dm)["chats"][0]["messages"]
        dm_img_id = [m["msg_id"] for m in dm_msgs if m.get("media") and m["media"]["media_type"] == "image"][0]

        code_exp_dm, out_exp_dm, err_exp_dm = self._run_cli(["export-media", "--msg-ids", str(dm_img_id), "--format", "json"])
        self.assertEqual(code_exp_dm, EXIT_SUCCESS, err_exp_dm)
        dm_exp = json.loads(out_exp_dm)["exported"][0]
        self.assertEqual(dm_exp["chat_id"], "wxid_alice")
        self.assertEqual(dm_exp["chat_type"], "direct")
        self.assertEqual(dm_exp["mime_type"], "image/png")
        self.assertEqual(dm_exp["xor_key_byte"], "0x3c")
        self.assertTrue(dm_exp["exported_path"].endswith(".png"))
        self.assertEqual(Path(dm_exp["exported_path"]).read_bytes(), raw_png)

    def test_08_search_and_mcp_server(self) -> None:
        """Verify cross-chat keyword search and JSON-RPC 2.0 MCP Stdio server (5 tools)."""
        code, out, _ = self._run_cli(["search", "--query", "报价单", "--context", "1", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS)
        s_res = json.loads(out)
        self.assertGreaterEqual(s_res["meta"]["match_count"], 2)

        # Also verify searching inside 1-on-1 direct chat
        code_dm_s, out_dm_s, _ = self._run_cli(
            ["search", "--query", "银行卡密码", "--type", "direct", "--format", "json"]
        )
        self.assertEqual(code_dm_s, EXIT_SUCCESS)
        dm_s_res = json.loads(out_dm_s)
        self.assertEqual(dm_s_res["meta"]["match_count"], 1)
        self.assertEqual(dm_s_res["matches"][0]["chat_id"], "wxid_alice")

        # Test MCP Server over stdin/stdout
        mcp_reqs = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "wechat_list_chats",
                            "arguments": {"chat_type": "all", "format": "json"},
                        },
                    }
                ),
            ]
        ) + "\n"
        in_buf = io.StringIO(mcp_reqs)
        out_buf = io.StringIO()
        with patch("sys.stdin", in_buf), patch("sys.stdout", out_buf):
            rc = main(["mcp-serve", "--config", str(self.config_path)])
        self.assertEqual(rc, 0)
        lines = [json.loads(line) for line in out_buf.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "wechat-localmind")
        self.assertEqual(len(lines[1]["result"]["tools"]), 5)
        self.assertFalse(lines[2]["result"]["isError"])
        mcp_chats = json.loads(lines[2]["result"]["content"][0]["text"])["chats"]
        self.assertEqual({c["chat_id"] for c in mcp_chats}, {"10001@chatroom", "wxid_alice"})

    def test_09_zstd_native_commoncrypto_and_snr_filtering(self) -> None:
        """Verify zstd decompression, corrupt zstd mojibake guard, vectorized PNG XOR, and SNR noise filtering."""
        # 1. Zstandard roundtrip (across stdlib / zstandard / ctypes libzstd / CLI)
        raw_xml = (
            "wxid_alice:\n<msg><appmsg><type>51</type><title>AI硬件趋势深度解析</title>"
            "<finderFeed><nickname>硬核科技</nickname><desc>2026最新供应链深度解读</desc></finderFeed>"
            "</appmsg></msg>"
        )
        compressed = compress_zstd_bytes(raw_xml.encode("utf-8"))
        if compressed is not None:
            parsed = parse_wechat_message_payload(49, None, compressed, None)
            self.assertEqual(parsed.sender_wxid_from_prefix, "wxid_alice")
            self.assertEqual(parsed.normalized_type, "link")
            self.assertIn("[视频号: 硬核科技: 2026最新供应链深度解读]", parsed.text)

        # Corrupt ZSTD frame must fail cleanly to "" instead of decoding binary bytes as UTF-16LE mojibake
        corrupt_zstd = b"\x28\xb5\x2f\xfd\xff\xff\x00\x01\xde\xad\xbe\xef"
        self.assertEqual(decompress_zstd_or_raw(corrupt_zstd), "")

        # 2. Pat ([拍一拍]) and <sysmsg> room notification SNR filtering
        pat_xml = '<sysmsg type="pat"><pat><template><![CDATA["Alice" 拍了拍 "张工"]]></template></pat></sysmsg>'
        pat_parsed = parse_wechat_message_payload(10002, pat_xml)
        self.assertTrue(pat_parsed.is_pat_message)
        self.assertEqual(pat_parsed.normalized_type, "pat")

        # 3. Red packet parsing & SNR noise folding classification
        rp_xml = "<msg><appmsg><type>2001</type><wcpayinfo><sendertitle>开工大吉</sendertitle></wcpayinfo></appmsg></msg>"
        rp_parsed = parse_wechat_message_payload(49, rp_xml)
        self.assertEqual(rp_parsed.normalized_type, "red_packet")
        self.assertEqual(rp_parsed.text, "[微信红包: 开工大吉]")

        # 4. Vectorized PNG .dat XOR decoding
        raw_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 32
        xor_png = bytes(b ^ 0xA5 for b in raw_png)
        decoded, ext, mime, key_used = detect_and_decode_wechat_dat_image(xor_png)
        self.assertEqual(ext, ".png")
        self.assertEqual(mime, "image/png")
        self.assertEqual(key_used, 0xA5)
        self.assertEqual(decoded, raw_png)

    def test_10_privacy_staging_purge_contacts_preservation_and_permissions(self) -> None:
        """Verify decrypted_raw staging is purged, all contacts (including private friends) are preserved in v2.0, and file perms are 0600/0700."""
        plain_contact = self.tmp_dir / "plain_contact.db"
        c_conn = sqlite3.connect(str(plain_contact))
        c_conn.execute(
            "INSERT INTO contact VALUES (?, ?, ?, ?, ?)",
            (8, "wxid_pure_private_friend", "私密好友昵称", "绝密私聊好友备注", "secret_alias"),
        )
        c_conn.commit()
        c_conn.close()
        encrypt_sqlite_to_sqlcipher(
            plain_contact,
            self.contact_dir / "contact.db",
            self.key_contact,
            cipher_version=4,
        )

        code, _, err = self._run_cli(["chats", "--fresh", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS, err)

        # 1. `snapshot/decrypted_raw/` must never remain on disk after snapshot build
        self.assertFalse((self.snapshot_dir / "decrypted_raw").exists())

        # 2. All contacts (including 1-on-1 private friends) are preserved in unified snapshot `wx_contacts`
        snap_db = self.snapshot_dir / "WeChat_Unified_snapshot.sqlite"
        self.assertTrue(snap_db.is_file())
        s_conn = sqlite3.connect(str(snap_db))
        usernames = {r[0] for r in s_conn.execute("SELECT username FROM wx_contacts").fetchall()}
        s_conn.close()
        self.assertIn("wxid_pure_private_friend", usernames)
        self.assertIn("10001@chatroom", usernames)
        self.assertIn("wxid_alice", usernames)

        # 3. File and directory permissions on POSIX
        if os.name != "nt":
            self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(snap_db.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.snapshot_dir.stat().st_mode & 0o777, 0o700)

    def test_11_cross_group_quote_isolation_and_path_traversal_defense(self) -> None:
        """Verify cross-group `<refermsg>` spoofing cannot leak blocked groups and `../` media paths are rejected."""
        outside_secret = self.tmp_dir / "outside_secret.pdf"
        outside_secret.write_bytes(b"%PDF-1.4 host secret outside account root")

        spoof_quote_xml = (
            '<msg><appmsg appid="" sdkver="0">'
            "<title>试探跨群引用越权</title><type>57</type>"
            "<refermsg><type>1</type><svrid>80001</svrid>"
            "<fromusr>wxid_alice</fromusr><displayname>Spoof</displayname>"
            "<content>客户端本地占位</content></refermsg>"
            "</appmsg></msg>"
        )
        traversal_file_xml = (
            "<msg><appmsg><title>outside_secret.pdf</title><type>6</type>"
            "<appattach><fileext>pdf</fileext></appattach>"
            "</appmsg></msg>"
        )

        plain_msg0 = self.tmp_dir / "plain_message_0.db"
        tbl_work = f"Msg_{_md5('10001@chatroom')}"
        m_conn = sqlite3.connect(str(plain_msg0))
        m_conn.execute(
            f"INSERT INTO {tbl_work} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (11, 90011, 49, self.now_ts - 400, 1, 0, spoof_quote_xml, None, None),
        )
        m_conn.execute(
            f"INSERT INTO {tbl_work} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                12,
                90012,
                49,
                self.now_ts - 390,
                1,
                0,
                traversal_file_xml,
                None,
                _encode_protobuf_field_string(2, "../../../outside_secret.pdf"),
            ),
        )
        m_conn.commit()
        m_conn.close()

        encrypt_sqlite_to_sqlcipher(
            plain_msg0,
            self.msg_dir / "message_0.db",
            self.key_msg0,
            cipher_version=4,
        )

        code, out, err = self._run_cli(["fetch", "--fresh", "--chats", "10001@chatroom", "--since", "24h", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS, err)
        # Blacklisted group 99999@chatroom server_id=80001 text ("今晚去哪聚餐？") must NEVER leak
        self.assertNotIn("今晚去哪聚餐", out)

        msgs = json.loads(out)["chats"][0]["messages"]
        trav_msg = [m for m in msgs if m.get("media") and m["media"].get("title") == "outside_secret.pdf"][0]
        self.assertFalse(trav_msg["media"]["local_available"])
        self.assertIsNone(trav_msg["media"]["file_size_bytes"])

        code_exp, _, err_exp = self._run_cli(["export-media", "--msg-ids", str(trav_msg["msg_id"]), "--format", "json"])
        self.assertEqual(code_exp, EXIT_POLICY_DENIED)
        self.assertEqual(json.loads(err_exp)["error_code"], "INVALID_SANDBOX_PATH")

    def test_12_incremental_cursor_monotonicity_out_of_order_and_recall(self) -> None:
        """Verify `--after-id` stays monotonic across row deletions, backdated syncs, and in-place message recalls."""
        code, out, err = self._run_cli(["fetch", "--chats", "10001@chatroom", "--since", "24h", "--format", "json"])
        self.assertEqual(code, EXIT_SUCCESS, err)
        init_payload = json.loads(out)
        init_latest_id = init_payload["meta"]["global_latest_msg_id"]
        self.assertEqual(init_latest_id, 12)
        orig_id_by_text = {m["text"]: m["msg_id"] for m in init_payload["chats"][0]["messages"]}

        plain_msg0 = self.tmp_dir / "plain_message_0.db"
        tbl_work = f"Msg_{_md5('10001@chatroom')}"
        tbl_blocked = f"Msg_{_md5('99999@chatroom')}"
        m_conn = sqlite3.connect(str(plain_msg0))
        # 1. Delete row in 99999@chatroom (previously shifted all subsequent msg_ids!)
        m_conn.execute(f"DELETE FROM {tbl_blocked} WHERE local_id = 1")
        # 2. In-place recall of local_id=4 ("收到") in 10001@chatroom
        m_conn.execute(
            f"UPDATE {tbl_work} SET local_type = 10002, message_content = ? WHERE local_id = 4",
            ('<sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["群友" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>',),
        )
        # 3. Insert backdated out-of-order synced message (create_time earlier than existing messages!)
        m_conn.execute(
            f"INSERT INTO {tbl_work} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (11, 90011, 1, self.now_ts - 585, 1, 0, "补同步的历史离线消息", None, None),
        )
        # 4. Insert normal newer message
        m_conn.execute(
            f"INSERT INTO {tbl_work} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (12, 90012, 1, self.now_ts - 480, 2, 0, "增量新消息测试", None, None),
        )
        m_conn.commit()
        m_conn.close()

        encrypt_sqlite_to_sqlcipher(
            plain_msg0,
            self.msg_dir / "message_0.db",
            self.key_msg0,
            cipher_version=4,
        )

        # Incremental fetch after init_latest_id (11) must return BOTH newly arrived rows with msg_id 12, 13
        code_inc, out_inc, err_inc = self._run_cli(
            ["fetch", "--fresh", "--chats", "10001@chatroom", "--after-id", str(init_latest_id), "--format", "json"]
        )
        self.assertEqual(code_inc, EXIT_SUCCESS, err_inc)
        inc_data = json.loads(out_inc)
        self.assertEqual(inc_data["meta"]["query_mode"], "incremental_cursor")
        chat_inc = inc_data["chats"][0]
        self.assertEqual(chat_inc["new_message_count"], 2)
        new_only = [m for m in chat_inc["messages"] if not m.get("is_context_buffer")]
        self.assertEqual({m["text"] for m in new_only}, {"补同步的历史离线消息", "增量新消息测试"})
        for m in new_only:
            self.assertGreater(m["msg_id"], init_latest_id)

        # Full fetch must show existing msg_ids never shifted and recalled local_id=4 ("收到") is gone
        code_full, out_full, _ = self._run_cli(["fetch", "--chats", "10001@chatroom", "--since", "24h", "--format", "json"])
        self.assertEqual(code_full, EXIT_SUCCESS)
        full_msgs = json.loads(out_full)["chats"][0]["messages"]
        full_id_by_text = {m["text"]: m["msg_id"] for m in full_msgs}
        self.assertEqual(
            full_id_by_text["我已经审阅完毕，马上安排财务。"],
            orig_id_by_text["我已经审阅完毕，马上安排财务。"],
        )
        self.assertNotIn("收到", full_id_by_text)

    def test_13_sqlcipher_wal_merge_pbkdf2_master_key_and_doctor_shard_check(self) -> None:
        """Verify multi-page SQLCipher `.db-wal` decryption, PBKDF2 master key reuse, and `doctor` shard key check."""
        # 1. Multi-page SQLCipher 4 `.db` + `.db-wal` merge with uncommitted trailing noise
        plain_wal_db = self.tmp_dir / "wal_src.db"
        c_init = sqlite3.connect(str(plain_wal_db))
        c_init.execute("PRAGMA page_size = 4096;")
        c_init.execute("VACUUM;")
        c_init.close()
        hdr = bytearray(plain_wal_db.read_bytes())
        hdr[20] = 80
        struct.pack_into(">H", hdr, 105, 4096 - 80)
        plain_wal_db.write_bytes(bytes(hdr))

        w_conn = sqlite3.connect(str(plain_wal_db))
        w_conn.execute("PRAGMA journal_mode = WAL;")
        w_conn.execute("CREATE TABLE wal_items (id INTEGER PRIMARY KEY, body TEXT);")
        w_conn.execute("INSERT INTO wal_items VALUES (1, 'seed');")
        w_conn.commit()
        w_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        for idx in range(2, 55):
            w_conn.execute("INSERT INTO wal_items VALUES (?, ?);", (idx, "W" * 300))
        w_conn.commit()

        salt_wal = os.urandom(16)
        wal_key = "cd" * 32
        enc_wal_db = self.tmp_dir / "enc_wal.db"
        enc_wal_file = Path(f"{enc_wal_db}-wal")
        encrypt_sqlite_to_sqlcipher(plain_wal_db, enc_wal_db, wal_key, cipher_version=4, salt=salt_wal)
        encrypt_sqlite_wal_to_sqlcipher(Path(f"{plain_wal_db}-wal"), enc_wal_file, wal_key, salt_wal, cipher_version=4)
        w_conn.close()
        # Append uncommitted garbage frame at tail of WAL
        with open(enc_wal_file, "ab") as wf:
            wf.write(os.urandom(24 + 4096))

        dec_wal_out = self.tmp_dir / "dec_wal.sqlite"
        dec_info = decrypt_sqlcipher_database(enc_wal_db, dec_wal_out, [wal_key])
        self.assertGreaterEqual(dec_info["wal_frames_applied"], 2)
        v_conn = sqlite3.connect(str(dec_wal_out))
        self.assertEqual(v_conn.execute("SELECT COUNT(*) FROM wal_items").fetchone()[0], 54)
        self.assertEqual(v_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        v_conn.close()

        # 2. PBKDF2 master key (`is_raw_key=False`) memory dump scan must preserve reusable master key across salts
        master_pass_hex = "ef" * 32
        shard_a = self.tmp_dir / "shard_a.db"
        shard_b = self.tmp_dir / "shard_b.db"
        encrypt_sqlite_to_sqlcipher(
            self.tmp_dir / "plain_contact.db", shard_a, master_pass_hex, cipher_version=4, is_raw_key=False
        )
        encrypt_sqlite_to_sqlcipher(
            self.tmp_dir / "plain_contact.db", shard_b, master_pass_hex, cipher_version=4, is_raw_key=False
        )
        salt_a = shard_a.read_bytes()[:16]
        dump_bytes = os.urandom(64) + bytes.fromhex(master_pass_hex) + salt_a + os.urandom(64)
        found_keys = extract_keys_from_memory_dump(dump_bytes, [shard_a])
        self.assertEqual(found_keys.get("shard_a.db"), master_pass_hex)
        dec_b = decrypt_sqlcipher_database(shard_b, self.tmp_dir / "dec_b.sqlite", [found_keys["shard_a.db"]])
        self.assertEqual(dec_b["cipher_version"], 4)

        # 3. `doctor` must fail closed if a newly rotated `message_1.db` shard lacks a valid key
        encrypt_sqlite_to_sqlcipher(
            self.tmp_dir / "plain_message_0.db",
            self.msg_dir / "message_1.db",
            "99" * 32,
            cipher_version=4,
        )
        code_doc, _, err_doc = self._run_cli(["doctor", "--format", "json"])
        self.assertEqual(code_doc, EXIT_ENV_OR_PERM_ERROR)
        self.assertIn("message_1.db", err_doc)

    def test_14_dat_signature_tightening_wechat4_v1_v2_and_hd_media_priority(self) -> None:
        """Verify BMP/RIFF collision guards, HD non-thumbnail path priority, and WeChat 4.x V1/V2 `.dat` decryption."""
        # 1. Fake 2-byte 'BM' collision (invalid bfSize) must NOT produce a corrupt .bmp
        fake_bm_plain = b"BM\xff\xff\x77\x01\x12\x34\x56\x78" + b"\xaa" * 30
        fake_bm_xor = bytes(b ^ 0x42 for b in fake_bm_plain)
        _, ext_fake, _, key_fake = detect_and_decode_wechat_dat_image(fake_bm_xor)
        self.assertEqual(ext_fake, ".dat")
        self.assertIsNone(key_fake)

        # Valid BMP (exact bfSize + zero reserved bytes) must decode cleanly
        valid_bmp = b"BM" + struct.pack("<I", 26) + b"\x00\x00\x00\x00" + struct.pack("<I", 14) + b"\x00" * 12
        bmp_dec, bmp_ext, bmp_mime, bmp_k = detect_and_decode_wechat_dat_image(bytes(b ^ 0x42 for b in valid_bmp))
        self.assertEqual((bmp_ext, bmp_mime, bmp_k), (".bmp", "image/bmp", 0x42))
        self.assertEqual(bmp_dec, valid_bmp)

        # RIFF WAVE audio must not be misidentified as WebP, while RIFF....WEBP succeeds
        fake_riff_wav = bytes(b ^ 0x11 for b in (b"RIFF\x10\x00\x00\x00WAVEfmt " + b"\x00" * 8))
        self.assertEqual(detect_and_decode_wechat_dat_image(fake_riff_wav)[1], ".dat")
        valid_webp = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 8
        self.assertEqual(detect_and_decode_wechat_dat_image(bytes(b ^ 0x11 for b in valid_webp))[1], ".webp")

        # 2. Protobuf media path extraction must prefer original/HD path over `*_t.dat` thumbnail
        dual_blob = _encode_protobuf_field_string(1, "Thumb/2026-11/pic_t.dat") + _encode_protobuf_field_string(
            2, "Image/2026-11/pic.dat"
        )
        self.assertEqual(extract_media_path_from_blob(dual_blob), "Image/2026-11/pic.dat")

        # 3. WeChat 4.x V1 (default key) and V2 (custom 16B AES key) `.dat` support
        raw_jpeg = (
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            + b"\x11\x22\x33\x44" * 10
            + b"\xff\xd9"
        )
        v1_dat = encode_wechat4_dat_image(raw_jpeg, version=1)
        dec_v1, ext_v1, _, _ = detect_and_decode_wechat_dat_image(v1_dat)
        self.assertEqual(ext_v1, ".jpg")
        self.assertEqual(dec_v1, raw_jpeg)

        custom_aes = b"MyCustom16ByteK!"
        v2_dat = encode_wechat4_dat_image(raw_jpeg, aes_key=custom_aes, version=2)
        _, ext_locked, mime_locked, _ = detect_and_decode_wechat_dat_image(v2_dat)
        self.assertEqual((ext_locked, mime_locked), (".dat", WECHAT4_DAT_MIME_LOCKED))

        (self.media_dir / "v2_hd.dat").write_bytes(v2_dat)
        plain_msg0 = self.tmp_dir / "plain_message_0.db"
        tbl_work = f"Msg_{_md5('10001@chatroom')}"
        m_conn = sqlite3.connect(str(plain_msg0))
        m_conn.execute(
            f"INSERT INTO {tbl_work} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                11,
                90011,
                3,
                self.now_ts - 100,
                1,
                0,
                '<msg><img hdlength="60" length="60" /></msg>',
                None,
                _encode_protobuf_field_string(2, "attach/v2_hd.dat"),
            ),
        )
        m_conn.commit()
        m_conn.close()
        encrypt_sqlite_to_sqlcipher(plain_msg0, self.msg_dir / "message_0.db", self.key_msg0, cipher_version=4)

        _, out_f, _ = self._run_cli(["fetch", "--fresh", "--chats", "10001@chatroom", "--since", "24h", "--format", "json"])
        v2_msg_id = json.loads(out_f)["chats"][0]["messages"][-1]["msg_id"]

        # Without `--dat-key`, V2 export fails closed with actionable Exit Code 2 instead of writing corrupt image
        code_nokey, _, err_nokey = self._run_cli(["export-media", "--msg-ids", str(v2_msg_id), "--format", "json"])
        self.assertEqual(code_nokey, EXIT_ENV_OR_PERM_ERROR)
        self.assertEqual(json.loads(err_nokey)["error_code"], "WECHAT4_V2_DAT_KEY_REQUIRED")

        # Configure `--dat-key` and verify clean `.jpg` export
        code_k, _, err_k = self._run_cli(["key", "--dat-key", custom_aes.decode("ascii"), "--format", "json"])
        self.assertEqual(code_k, EXIT_SUCCESS, err_k)
        code_ok, out_ok, err_ok = self._run_cli(["export-media", "--msg-ids", str(v2_msg_id), "--format", "json"])
        self.assertEqual(code_ok, EXIT_SUCCESS, err_ok)
        exp_item = json.loads(out_ok)["exported"][0]
        self.assertEqual(exp_item["mime_type"], "image/jpeg")
        self.assertEqual(Path(exp_item["exported_path"]).read_bytes(), raw_jpeg)

    def test_15_recorditem_forwarded_history_voicetrans_ms_timestamp_and_fts5_search(self) -> None:
        """Verify `<recorditem>` merged history, `<voicetrans>`, ms epoch normalization, and 2-char/4-char fast search."""
        merged_xml = (
            "<msg><appmsg><title>架构评审群的聊天记录</title><type>19</type>"
            "<recorditem><![CDATA[<recordinfo><datalist>"
            "<dataitem><sourcename>林架构</sourcename><datadesc>分布式事务补偿方案定稿</datadesc></dataitem>"
            "<dataitem><sourcename>赵测试</sourcename><datadesc>压测吞吐达标</datadesc></dataitem>"
            "</datalist></recordinfo>]]></recorditem></appmsg></msg>"
        )
        voicetrans_xml = (
            '<msg><voicemsg endflag="1" length="4096" voicelength="8000" />'
            '<voicetrans transtext="明早九点准时召开灰度复盘会" /></msg>'
        )

        plain_msg0 = self.tmp_dir / "plain_message_0.db"
        tbl_work = f"Msg_{_md5('10001@chatroom')}"
        m_conn = sqlite3.connect(str(plain_msg0))
        # Use millisecond create_time (`* 1000`) to verify ingestion-time second normalization
        m_conn.execute(
            f"INSERT INTO {tbl_work} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (11, 90011, 49, (self.now_ts - 120) * 1000, 1, 0, merged_xml, None, None),
        )
        m_conn.execute(
            f"INSERT INTO {tbl_work} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (12, 90012, 34, (self.now_ts - 110) * 1000, 2, 0, voicetrans_xml, None, None),
        )
        m_conn.commit()
        m_conn.close()
        encrypt_sqlite_to_sqlcipher(plain_msg0, self.msg_dir / "message_0.db", self.key_msg0, cipher_version=4)

        code_f, out_f, err_f = self._run_cli(
            ["fetch", "--fresh", "--chats", "10001@chatroom", "--since", "24h", "--format", "json"]
        )
        self.assertEqual(code_f, EXIT_SUCCESS, err_f)
        msgs = json.loads(out_f)["chats"][0]["messages"]
        texts_joined = "\n".join(m["text"] for m in msgs)
        self.assertIn("林架构: 分布式事务补偿方案定稿", texts_joined)
        self.assertIn("赵测试: 压测吞吐达标", texts_joined)
        self.assertIn("[语音转文字] 明早九点准时召开灰度复盘会", texts_joined)

        # 2-char Chinese query (hits SQLite `instr(search_text, ?)`)
        c2, out2, _ = self._run_cli(["search", "--query", "压测", "--format", "json"])
        self.assertEqual(c2, EXIT_SUCCESS)
        self.assertEqual(json.loads(out2)["meta"]["match_count"], 1)

        # 4-char Chinese query (hits FTS5 trigram index `wx_messages_fts`)
        c4, out4, _ = self._run_cli(["search", "--query", "灰度复盘", "--format", "json"])
        self.assertEqual(c4, EXIT_SUCCESS)
        self.assertEqual(json.loads(out4)["meta"]["match_count"], 1)

    def test_16_mcp_hardening_annotations_and_windows_compat_helpers(self) -> None:
        """Verify MCP `readOnlyHint` annotations, batch/non-dict JSON-RPC resilience, and Windows path/URI helpers."""
        mcp_reqs = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                json.dumps([{"jsonrpc": "2.0", "id": 2, "method": "ping"}]),
                json.dumps([]),
                json.dumps(12345),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "unknown_tool_xyz", "arguments": {}},
                    }
                ),
            ]
        ) + "\n"

        # Point config to a non-existent wx_data_dir to prove unknown tool validation happens BEFORE ensure_snapshot()
        bad_cfg_path = self.tmp_dir / "bad_cfg.json"
        bad_cfg = AppConfig(wx_data_dir=str(self.tmp_dir / "missing_wx"), snapshot_dir=str(self.snapshot_dir))
        bad_cfg.save(bad_cfg_path)

        in_buf = io.StringIO(mcp_reqs)
        out_buf = io.StringIO()
        with patch("sys.stdin", in_buf), patch("sys.stdout", out_buf):
            rc = main(["mcp-serve", "--config", str(bad_cfg_path)])
        self.assertEqual(rc, 0)
        resps = [json.loads(line) for line in out_buf.getvalue().strip().splitlines()]
        self.assertEqual(len(resps), 5)

        tools = resps[0]["result"]["tools"]
        self.assertEqual(len(tools), 5)
        for t in tools:
            self.assertTrue(t["annotations"]["readOnlyHint"])
            self.assertFalse(t["annotations"]["destructiveHint"])
        by_name = {t["name"]: t for t in tools}
        self.assertIn("wechat_list_chats", by_name)
        self.assertIn("chat_type", by_name["wechat_list_chats"]["inputSchema"]["properties"])
        self.assertIn("fresh", by_name["wechat_search_messages"]["inputSchema"]["properties"])
        self.assertIn("fresh", by_name["wechat_export_media"]["inputSchema"]["properties"])

        # Batch array response
        self.assertIsInstance(resps[1], list)
        self.assertEqual(resps[1][0]["id"], 2)
        # Empty array and scalar must return -32600 Invalid Request without crashing stdio loop
        self.assertEqual(resps[2]["error"]["code"], -32600)
        self.assertEqual(resps[3]["error"]["code"], -32600)
        # Unknown tool must return MCP tool error directly without failing on missing WeChat directory
        self.assertTrue(resps[4]["result"]["isError"])
        self.assertIn("Unknown tool: unknown_tool_xyz", resps[4]["result"]["content"][0]["text"])

        # Windows & epoch helper unit checks
        self.assertEqual(normalize_epoch_sec(1700000000999), 1700000000)
        ro_uri = make_ro_sqlite_uri(self.config_path)
        self.assertTrue(ro_uri.startswith("file://"))
        self.assertTrue(ro_uri.endswith("?mode=ro"))
        with patch.object(sys, "platform", "win32"), patch.dict(
            os.environ, {"LOCALAPPDATA": "/tmp/mock_win_localappdata"}, clear=False
        ):
            win_dir = _resolve_default_app_support_dir()
            self.assertEqual(win_dir.name, "WeChat-LocalMind")

    def test_17_official_account_and_filehelper_extraction(self) -> None:
        """Verify `gh_*` official accounts, `filehelper` built-in session, `ALL_OFFICIAL`, and `set-scope official`."""
        plain_contact = self.tmp_dir / "plain_contact.db"
        c_conn = sqlite3.connect(str(plain_contact))
        c_conn.execute(
            "INSERT INTO contact VALUES (?, ?, ?, ?, ?)",
            (8, "gh_technews001", "科技前沿观察", "", ""),
        )
        c_conn.commit()
        c_conn.close()
        encrypt_sqlite_to_sqlcipher(plain_contact, self.contact_dir / "contact.db", self.key_contact, cipher_version=4)

        plain_msg0 = self.tmp_dir / "plain_message_0.db"
        tbl_gh_named = f"Msg_{_md5('gh_technews001')}"
        tbl_gh_anon = f"Msg_{_md5('gh_nocontact9999')}"
        tbl_fh = f"Msg_{_md5('filehelper')}"
        m_conn = sqlite3.connect(str(plain_msg0))
        m_conn.executescript(
            f"""
            CREATE TABLE {tbl_gh_named} (
                local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
                create_time INTEGER, real_sender_id INTEGER, is_send INTEGER,
                message_content TEXT, compress_content BLOB, packed_info_data BLOB
            );
            CREATE TABLE {tbl_gh_anon} (
                local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
                create_time INTEGER, real_sender_id INTEGER, is_send INTEGER,
                message_content TEXT, compress_content BLOB, packed_info_data BLOB
            );
            CREATE TABLE {tbl_fh} (
                local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
                create_time INTEGER, real_sender_id INTEGER, is_send INTEGER,
                message_content TEXT, compress_content BLOB, packed_info_data BLOB
            );
            """
        )
        m_conn.execute("INSERT INTO Name2Id (user_name) VALUES (?)", ("gh_technews001",))
        m_conn.execute("INSERT INTO Name2Id (user_name) VALUES (?)", ("gh_nocontact9999",))
        m_conn.execute(
            f"INSERT INTO {tbl_gh_named} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                1,
                60001,
                49,
                self.now_ts - 80,
                7,
                0,
                "<msg><appmsg><title>2026端侧AI芯片架构深度报告</title><type>5</type><url>https://example.com/ai-chip</url></appmsg></msg>",
                None,
                None,
            ),
        )
        m_conn.execute(
            f"INSERT INTO {tbl_gh_anon} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, 60002, 1, self.now_ts - 70, 8, 0, "服务号推送通知", None, None),
        )
        m_conn.execute(
            f"INSERT INTO {tbl_fh} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, 60003, 1, self.now_ts - 60, 6, 1, "备忘：下午三点对账", None, None),
        )
        m_conn.commit()
        m_conn.close()
        encrypt_sqlite_to_sqlcipher(plain_msg0, self.msg_dir / "message_0.db", self.key_msg0, cipher_version=4)

        # 1. `chats --type official` lists both gh_* official accounts with resolved & fallback names
        code_c, out_c, err_c = self._run_cli(["chats", "--fresh", "--type", "official", "--format", "json"])
        self.assertEqual(code_c, EXIT_SUCCESS, err_c)
        off_chats = {c["chat_id"]: c for c in json.loads(out_c)["chats"]}
        self.assertEqual(set(off_chats.keys()), {"gh_technews001", "gh_nocontact9999"})
        self.assertEqual(off_chats["gh_technews001"]["chat_name"], "科技前沿观察")
        self.assertEqual(off_chats["gh_nocontact9999"]["chat_name"], "公众号(9999)")

        # 2. `fetch --chats ALL_OFFICIAL` extracts official account feeds
        code_fo, out_fo, err_fo = self._run_cli(["fetch", "--chats", "ALL_OFFICIAL", "--since", "24h", "--format", "json"])
        self.assertEqual(code_fo, EXIT_SUCCESS, err_fo)
        fo_by_id = {c["chat_id"]: c for c in json.loads(out_fo)["chats"]}
        self.assertIn("gh_technews001", fo_by_id)
        self.assertIn("2026端侧AI芯片架构深度报告", fo_by_id["gh_technews001"]["messages"][0]["text"])
        self.assertEqual(fo_by_id["gh_nocontact9999"]["messages"][0]["sender_name"], "公众号(9999)")

        # 3. `fetch --chats filehelper` resolves built-in "文件传输助手"
        code_fh, out_fh, err_fh = self._run_cli(["fetch", "--chats", "filehelper", "--since", "24h", "--format", "json"])
        self.assertEqual(code_fh, EXIT_SUCCESS, err_fh)
        fh_chat = json.loads(out_fh)["chats"][0]
        self.assertEqual(fh_chat["chat_name"], "文件传输助手")
        self.assertEqual(fh_chat["chat_type"], "direct")
        self.assertEqual(fh_chat["messages"][0]["text"], "备忘：下午三点对账")

        # 4. `search --type official` scopes search exclusively to official accounts
        code_so, out_so, err_so = self._run_cli(["search", "--query", "芯片", "--type", "official", "--format", "json"])
        self.assertEqual(code_so, EXIT_SUCCESS, err_so)
        so_res = json.loads(out_so)
        self.assertEqual(so_res["meta"]["match_count"], 1)
        self.assertEqual(so_res["matches"][0]["chat_id"], "gh_technews001")

        # 5. `config set-scope official` permits gh_* while denying wxid_alice and 10001@chatroom with CHAT_SCOPE_DENIED
        self.assertEqual(self._run_cli(["config", "set-scope", "official"])[0], EXIT_SUCCESS)
        self.assertEqual(self._run_cli(["fetch", "--chats", "gh_technews001", "--format", "json"])[0], EXIT_SUCCESS)
        code_dm_den, _, err_dm_den = self._run_cli(["fetch", "--chats", "wxid_alice", "--format", "json"])
        self.assertEqual(code_dm_den, EXIT_POLICY_DENIED)
        self.assertEqual(json.loads(err_dm_den)["error_code"], "CHAT_SCOPE_DENIED")
        code_grp_den, _, err_grp_den = self._run_cli(["fetch", "--chats", "10001@chatroom", "--format", "json"])
        self.assertEqual(code_grp_den, EXIT_POLICY_DENIED)
        self.assertEqual(json.loads(err_grp_den)["error_code"], "CHAT_SCOPE_DENIED")

    def _run_with_config(self, config_path: Path, args: list[str]) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        env = {
            "WECHAT_LOCALMIND_DATA_DIR": str(self.wx_root),
            "WECHAT_LOCALMIND_SNAPSHOT_DIR": str(self.snapshot_dir),
        }
        with patch("sys.stdin", io.StringIO("")), patch("sys.stdout", out_buf), patch(
            "sys.stderr", err_buf
        ), patch.dict(os.environ, env):
            code = main([*args, "--config", str(config_path)])
        return code, out_buf.getvalue(), err_buf.getvalue()

    def _rebuild_messages(self, chats: dict[str, list[tuple[int, str]]]) -> None:
        """用 {会话: [(local_type, 正文)]} 重建加密的 message_0.db；create_time 按写入顺序递增。"""
        plain = self.tmp_dir / "plain_rebuild.db"
        plain.unlink(missing_ok=True)
        conn = sqlite3.connect(str(plain))
        conn.executescript("PRAGMA page_size = 4096; CREATE TABLE Name2Id (user_name TEXT);")
        conn.execute("INSERT INTO Name2Id VALUES ('wxid_alice')")
        svr = 0
        for chat_id, rows in chats.items():
            tbl = f"Msg_{_md5(chat_id)}"
            conn.execute(
                f"CREATE TABLE {tbl} (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
                "create_time INTEGER, real_sender_id INTEGER, is_send INTEGER, message_content TEXT, "
                "compress_content BLOB, packed_info_data BLOB)"
            )
            for idx, (ltype, text) in enumerate(rows, 1):
                svr += 1
                conn.execute(
                    f"INSERT INTO {tbl} VALUES (?, ?, ?, ?, 1, 0, ?, NULL, NULL)",
                    (idx, 100000 + svr, ltype, self.now_ts - 3000 + idx, text),
                )
        conn.commit()
        conn.close()
        encrypt_sqlite_to_sqlcipher(plain, self.msg_dir / "message_0.db", self.key_msg0, cipher_version=4)

    def _mcp(self, name: str, arguments: dict) -> tuple[str, bool]:
        from wx_localmind.mcp_server import _execute_mcp_tool

        return _execute_mcp_tool(name, arguments, self.config_path)

    def test_18_explicit_missing_config_is_rejected(self) -> None:
        """--config 写错路径时必须报错，不能静默改用默认的全量范围。"""
        missing = self.tmp_dir / "typo" / "config.json"
        for args in (["chats"], ["fetch", "--chats", "ALL_ALLOWED"], ["config", "show"], ["mcp-serve"]):
            code, out, err = self._run_with_config(missing, args)
            self.assertEqual(code, EXIT_USAGE_ERROR, args)
            self.assertEqual(out, "")
            self.assertEqual(json.loads(err)["error_code"], "CONFIG_NOT_FOUND")
        self.assertFalse(missing.exists())

        # 写入类命令仍可用来新建配置
        code, _, err = self._run_with_config(missing, ["config", "set-scope", "groups"])
        self.assertEqual(code, EXIT_SUCCESS, err)
        self.assertEqual(json.loads(missing.read_text(encoding="utf-8"))["chat_scope"], "groups")

    def test_19_incremental_cursor_never_skips_messages(self) -> None:
        pat = '<sysmsg type="pat"><pat><template>a 拍了拍 b</template></pat></sysmsg>'
        self._rebuild_messages(
            {
                "10001@chatroom": [(10002, pat)] * 3 + [(1, f"重要消息{i}") for i in range(4)],
                "wxid_alice": [(1, "私聊新消息")],
            }
        )
        for target, expected in (
            ("10001@chatroom", {f"重要消息{i}" for i in range(4)}),
            ("ALL_ALLOWED", {f"重要消息{i}" for i in range(4)} | {"私聊新消息"}),
        ):
            seen: set[str] = set()
            cursor = 0
            for _ in range(10):
                code, out, err = self._run_cli(
                    ["fetch", "--chats", target, "--after-id", str(cursor), "--limit", "3",
                     "--context-buffer", "0", "--format", "json", "--fresh"]
                )
                self.assertEqual(code, EXIT_SUCCESS, err)
                res = json.loads(out)
                seen |= {m["text"] for c in res["chats"] for m in c["messages"]}
                nxt = res["meta"]["next_after_msg_id"]
                if not any(c["has_more"] for c in res["chats"]):
                    break
                self.assertGreater(nxt, cursor)
                cursor = nxt
            self.assertEqual(seen, expected, target)
            self.assertEqual(nxt, res["meta"]["global_latest_msg_id"])

    def test_20_search_ands_multiple_terms(self) -> None:
        def texts(query: str) -> list[str]:
            code, out, err = self._run_cli(["search", "--query", query, "--context", "0", "--format", "json"])
            self.assertEqual(code, EXIT_SUCCESS, err)
            return [m["matched_message"]["text"] for m in json.loads(out)["matches"]]

        # 长词走 FTS，两字词走 instr，混合时都要命中
        self.assertEqual(len(texts("报价单 下调")), 1)
        self.assertEqual(len(texts("芯片报价单 Q4")), 1)
        self.assertEqual(len(texts("核对 下调")), 1)
        self.assertEqual(texts("报价单 不存在的词"), [])
        self.assertEqual(texts('"报价单 下调"'), [])
        self.assertEqual(texts("%"), [t for t in texts("5%")])

    def test_21_mcp_output_budget_and_lossless_continuation(self) -> None:
        text = "这批货的交期需要再确认一下，周五之前给我回复"
        self._rebuild_messages(
            {
                "10001@chatroom": [(1, f"{text}{i}") for i in range(0, 225)],
                "wxid_alice": [(1, f"{text}{i}") for i in range(225, 450)],
            }
        )
        # 默认参数下也不能超过默认上限
        out, is_err = self._mcp("wechat_fetch_messages", {"chat_ids": ["ALL_ALLOWED"], "fresh": True})
        self.assertFalse(is_err, out)
        self.assertLessEqual(len(out), 20000)
        self.assertIn("OUTPUT_TRUNCATED", out)

        limit = 6000
        for fmt in ("markdown", "json"):
            seen: list[int] = []
            cursor = 0
            for _ in range(400):
                out, is_err = self._mcp(
                    "wechat_fetch_messages",
                    {"chat_ids": ["ALL_ALLOWED"], "after_msg_id": cursor, "context_buffer": 2,
                     "format": fmt, "max_chars": limit},
                )
                self.assertFalse(is_err, out)
                self.assertLessEqual(len(out), limit)
                m = re.search(r"next_after_msg_id\W+(\d+)", out)
                self.assertIsNotNone(m)
                if fmt == "json":
                    seen.extend(
                        int(x["text"][len(text):])
                        for c in json.loads(out)["chats"] for x in c["messages"] if not x["is_context_buffer"]
                    )
                else:
                    for part in re.split(r"\n## ", out)[1:]:
                        fresh_part = part.split("新增消息] ---")[-1]
                        seen.extend(int(x) for x in re.findall(rf"{text}(\d+)", fresh_part))
                cursor = int(m.group(1))
                if cursor >= 450:
                    break
            self.assertEqual(sorted(seen), list(range(450)), fmt)

        out, is_err = self._mcp(
            "wechat_search_messages", {"query": "交期", "limit": 200, "format": "json", "max_chars": limit}
        )
        self.assertFalse(is_err, out)
        self.assertLessEqual(len(out), limit)
        self.assertTrue(json.loads(out)["meta"]["truncated"])

        # 单条超长消息也不能突破上限
        self._rebuild_messages({"10001@chatroom": [(1, "长" * 50000)]})
        out, is_err = self._mcp(
            "wechat_fetch_messages", {"chat_ids": ["10001@chatroom"], "since": "24h", "max_chars": limit, "fresh": True}
        )
        self.assertFalse(is_err, out)
        self.assertLessEqual(len(out), limit)
        self.assertIn("原文 50000 字", out)

    def test_22_launcher_has_no_personal_path(self) -> None:
        launcher = PROJECT_ROOT / "bin" / "wechat-localmind"
        self.assertNotRegex(launcher.read_text(encoding="utf-8"), r"/(Users|home)/[^/\s]+/")

    def test_23_mcp_never_widens_scope_when_default_config_disappears(self) -> None:
        """MCP 运行中默认位置的配置被删除时必须报错，不能放宽成默认的全量范围。"""
        from wx_localmind import config as config_module
        from wx_localmind.mcp_server import run_mcp_stdio_server

        default_path = self.tmp_dir / "default_home" / "config.json"
        default_path.parent.mkdir()
        # 先建好快照，后面每次调用只看配置怎样生效
        code, _, err = self._run_cli(["chats", "--fresh"])
        self.assertEqual(code, EXIT_SUCCESS, err)
        restricted = json.dumps({**json.loads(self.config_path.read_text(encoding="utf-8")), "chat_scope": "groups"})

        def requests():
            def call(req_id: int) -> str:
                params = {"name": "wechat_list_chats", "arguments": {}}
                return json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": params}) + "\n"

            yield call(1)  # 从未有过配置，按默认范围运行
            default_path.write_text(restricted, encoding="utf-8")
            yield call(2)
            default_path.unlink()
            yield call(3)
            yield call(4)
            default_path.write_text(restricted, encoding="utf-8")
            yield call(5)

        out_buf = io.StringIO()
        env = {"WECHAT_LOCALMIND_DATA_DIR": str(self.wx_root), "WECHAT_LOCALMIND_SNAPSHOT_DIR": str(self.snapshot_dir)}
        with patch.object(config_module, "DEFAULT_CONFIG_PATH", default_path), patch.dict(os.environ, env), patch(
            "sys.stdin", requests()
        ), patch("sys.stdout", out_buf):
            self.assertEqual(run_mcp_stdio_server(None), EXIT_SUCCESS)

        results = {}
        for line in out_buf.getvalue().splitlines():
            resp = json.loads(line)
            results[resp["id"]] = (resp["result"]["isError"], json.loads(resp["result"]["content"][0]["text"]))
        self.assertIn("direct", {c["chat_type"] for c in results[1][1]["chats"]})
        for req_id in (2, 5):
            self.assertFalse(results[req_id][0], results[req_id][1])
            self.assertEqual({c["chat_type"] for c in results[req_id][1]["chats"]}, {"group"})
        for req_id in (3, 4):
            self.assertTrue(results[req_id][0], f"第 {req_id} 次调用放开了范围")
            self.assertEqual(results[req_id][1]["error_code"], "CONFIG_NOT_FOUND")

    def test_24_config_load_fails_closed(self) -> None:
        """配置在检查后消失、或因权限读不到时，不能当成没有配置。"""
        from wx_localmind import config as config_module
        from wx_localmind.config import AppConfig
        from wx_localmind.errors import UsageError

        locked = self.tmp_dir / "locked"
        locked.mkdir()
        path = locked / "config.json"
        path.write_text(json.dumps({"chat_scope": "groups"}), encoding="utf-8")

        real_exists = Path.exists

        def exists_then_vanish(target: Path, **kwargs: bool) -> bool:
            found = real_exists(target, **kwargs)
            if target == path:
                target.unlink(missing_ok=True)
            return found

        with patch.object(Path, "exists", exists_then_vanish):
            try:
                scope = AppConfig.load(path).chat_scope
            except UsageError:
                scope = "groups"
        self.assertEqual(scope, "groups")

        if os.name == "nt" or os.geteuid() == 0:
            return  # 这两种环境下 chmod 挡不住读取
        path.write_text(json.dumps({"chat_scope": "groups"}), encoding="utf-8")
        locked.chmod(0o000)
        try:
            with patch.object(config_module, "DEFAULT_CONFIG_PATH", path), self.assertRaises(UsageError):
                AppConfig.load()
        finally:
            locked.chmod(0o700)

    def test_25_invalid_access_settings_are_rejected(self) -> None:
        """控制访问范围的字段写错时必须报错，不能当成默认的黑名单模式放行。"""
        from wx_localmind.config import AppConfig
        from wx_localmind.errors import UsageError

        path = self.tmp_dir / "access.json"

        def load(**raw: object) -> AppConfig:
            path.write_text(json.dumps(raw), encoding="utf-8")
            return AppConfig.load(path)

        for mode in ("whitelst", "", None, ["whitelist"]):
            with self.subTest(filter_mode=mode), self.assertRaisesRegex(UsageError, "filter_mode"):
                load(filter_mode=mode)
        for key in ("blacklist_chats", "whitelist_chats"):
            for value in ("10001@chatroom", {"10001@chatroom": True}, None, [1], [""]):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(UsageError, key):
                    load(**{key: value})

        # 大小写和首尾空格不影响含义，按正确写法处理
        self.assertFalse(load(filter_mode=" Whitelist ").is_chat_allowed("10001@chatroom"))
        self.assertTrue(load(filter_mode="whitelist", whitelist_chats=[" 10001@chatroom"]).is_chat_allowed("10001@chatroom"))
        self.assertFalse(load(blacklist_chats=["10001@chatroom "]).is_chat_allowed("10001@chatroom"))
        self.assertTrue(load().is_chat_allowed("10001@chatroom"))

        # 命令行和 MCP 都要在读到聊天内容之前失败
        path.write_text(json.dumps({"filter_mode": "whitelst"}), encoding="utf-8")
        for args in (["chats"], ["mcp-serve"]):
            code, out, err = self._run_with_config(path, args)
            self.assertEqual(code, EXIT_USAGE_ERROR, args)
            self.assertEqual(out, "")
            self.assertIn("filter_mode", json.loads(err)["message"])


if __name__ == "__main__":
    unittest.main()
