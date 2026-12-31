#!/usr/bin/env python3
"""Unit tests for scripts/pa_common.py.

Run: python3 -m unittest discover -s <repo>/tests -p "test_common.py"
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import windows_help  # noqa: E402,F401
sys.dont_write_bytecode = True

import pa_common as pc  # noqa: E402

# Work under the repository's scratch area when it exists (its path has
# spaces in it, which is the point), else under the system temp directory.
_WORK = HERE.parent / "fixtures" / "work"
WORK_BASE = str(_WORK / "common-tests") if _WORK.is_dir() else None


def put(root, rel, data="", mode=None):
    """Create a file (str -> UTF-8, bytes -> as given) with parent dirs."""
    p = os.path.join(str(root), rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
    if mode is not None:
        os.chmod(p, mode)
    return p


def raw(path):
    with open(str(path), "rb") as f:
        return f.read()


def fake(prefix, body="aB3dE5gH7jK9", times=4):
    """A secret-shaped string built at run time, so that no key-like literal
    sits in the source."""
    return prefix + body * times


class TmpCase(unittest.TestCase):
    def setUp(self):
        if WORK_BASE:
            os.makedirs(WORK_BASE, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="t-", dir=WORK_BASE)
        # a project folder with a space and CJK in its name
        self.root = os.path.join(self.tmp, "my 项目 folder")
        os.makedirs(self.root)
        self._env = os.environ.pop(pc.STATE_DIR_ENV, None)

    def tearDown(self):
        if self._env is not None:
            os.environ[pc.STATE_DIR_ENV] = self._env
        else:
            os.environ.pop(pc.STATE_DIR_ENV, None)
        for dirpath, dirnames, filenames in os.walk(self.tmp):
            for n in dirnames + filenames:
                try:
                    os.chmod(os.path.join(dirpath, n), 0o700)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)
        if WORK_BASE:
            try:
                os.rmdir(WORK_BASE)
            except OSError:
                pass

    def state(self, *parts):
        return os.path.join(self.root, *pc.DEFAULT_STATE_DIR.split("/"), *parts)


# ------------------------------------------------------------------ config

class ConfigTests(TmpCase):
    def test_defaults_match_the_documented_table(self):
        cfg = pc.load_config(self.root)
        self.assertEqual(cfg["planner_cmd"], ["claude", "-p", "--tools", "", "--strict-mcp-config",
                          "--settings", '{"disableAllHooks":true}'])
        self.assertEqual(cfg["planner_timeout"], 900)
        self.assertIsNone(cfg["session_digest_cmd"])
        self.assertIsNone(cfg["sessions_dir"])
        self.assertEqual(cfg["stale_days"], 3)
        self.assertEqual(cfg["kept_days"], 30)
        self.assertEqual(cfg["quiet_minutes"], 10)
        self.assertEqual(cfg["max_moves"], 200)
        self.assertEqual(cfg["keep_runs"], 30)
        self.assertEqual(cfg["status_dated_lines"], 8)
        self.assertEqual(cfg["record_max_lines"], 300)
        self.assertEqual(cfg["state_dir"], ".claude/project-architect")
        self.assertEqual(cfg["external_ref_globs"], [
            "~/Library/LaunchAgents/*.plist", "~/.config/systemd/user/*.service",
            "~/.config/systemd/user/*.timer", "~/.claude/settings.json"])
        self.assertEqual(cfg["rule_scan_exclude"], [])
        # every key of the documented table, and no other
        self.assertEqual(sorted(cfg), sorted([
            "planner_cmd", "planner_timeout", "session_digest_cmd", "sessions_dir", "stale_days", "kept_days",
            "quiet_minutes", "max_moves", "keep_runs", "external_ref_globs",
            "rule_scan_exclude", "state_dir", "status_dated_lines", "record_max_lines",
            "max_depth", "depth_exempt", "name_exempt"]))

    def test_record_length_settings(self):
        """status_dated_lines and record_max_lines: the limits behind the
        status-history and record-long findings."""
        path = ".claude/project-architect/config.json"
        put(self.root, path, json.dumps({"status_dated_lines": 3, "record_max_lines": 0}))
        cfg = pc.load_config(self.root)
        self.assertEqual((cfg["status_dated_lines"], cfg["record_max_lines"]), (3, 0))
        for bad in ({"status_dated_lines": "8"}, {"status_dated_lines": True},
                    {"status_dated_lines": -1}, {"status_dated_lines": 2.5},
                    {"status_dated_lines": None}, {"record_max_lines": "300"},
                    {"record_max_lines": False}, {"record_max_lines": -300},
                    {"record_max_lines": 12.0}, {"record_max_lines": [300]}):
            put(self.root, path, json.dumps(bad))
            with self.assertRaises(pc.ConfigError, msg=repr(bad)) as cm:
                pc.load_config(self.root)
            self.assertIn(list(bad)[0], str(cm.exception))

    def test_rule_scan_exclude_is_a_list_of_globs(self):
        put(self.root, ".claude/project-architect/config.json",
            json.dumps({"rule_scan_exclude": ["vendor/**", "模板/"]}))
        self.assertEqual(pc.load_config(self.root)["rule_scan_exclude"], ["vendor/**", "模板/"])
        put(self.root, ".claude/project-architect/config.json", '{"rule_scan_exclude": null}')
        self.assertEqual(pc.load_config(self.root)["rule_scan_exclude"], [])
        for bad in ("vendor", [1], {"a": 1}):
            put(self.root, ".claude/project-architect/config.json",
                json.dumps({"rule_scan_exclude": bad}))
            with self.assertRaises(pc.ConfigError) as cm:
                pc.load_config(self.root)
            self.assertIn("rule_scan_exclude", str(cm.exception))

    def test_returns_a_fresh_copy(self):
        cfg = pc.load_config(self.root)
        cfg["planner_cmd"].append("x")
        cfg["external_ref_globs"].clear()
        self.assertNotIn("x", pc.load_config(self.root)["planner_cmd"])
        self.assertTrue(pc.DEFAULT_CONFIG["external_ref_globs"])

    def test_load_config_creates_nothing(self):
        pc.load_config(self.root)
        pc.state_dir(self.root)
        self.assertEqual(os.listdir(self.root), [])

    def test_file_overrides_and_unknown_keys_pass_through(self):
        put(self.root, ".claude/project-architect/config.json",
            json.dumps({"max_moves": 5, "stale_days": 0, "my_own_key": {"a": 1}}))
        cfg = pc.load_config(self.root)
        self.assertEqual(cfg["max_moves"], 5)
        self.assertEqual(cfg["stale_days"], 0)
        self.assertEqual(cfg["quiet_minutes"], 10)
        self.assertEqual(cfg["my_own_key"], {"a": 1})

    def test_bom_in_config_is_tolerated(self):
        put(self.root, ".claude/project-architect/config.json",
            b"\xef\xbb\xbf" + b'{"keep_runs": 7}')
        self.assertEqual(pc.load_config(self.root)["keep_runs"], 7)

    def test_malformed_json_raises_naming_the_file(self):
        p = put(self.root, ".claude/project-architect/config.json", '{"max_moves": 5,')
        with self.assertRaises(pc.ConfigError) as cm:
            pc.load_config(self.root)
        self.assertIn(p.replace(os.sep, "/"), str(cm.exception).replace(os.sep, "/"))
        self.assertIsInstance(cm.exception, ValueError)

    def test_non_object_config_raises(self):
        put(self.root, ".claude/project-architect/config.json", "[1, 2]")
        with self.assertRaises(pc.ConfigError):
            pc.load_config(self.root)

    def test_wrong_types_raise(self):
        bad = [{"max_moves": "many"}, {"max_moves": True}, {"keep_runs": -1},
               {"quiet_minutes": 1.5}, {"planner_cmd": []}, {"planner_cmd": [1]},
               {"planner_cmd": None}, {"planner_timeout": 0}, {"sessions_dir": 3},
               {"external_ref_globs": "x"}, {"session_digest_cmd": 5}]
        for doc in bad:
            put(self.root, ".claude/project-architect/config.json", json.dumps(doc))
            with self.assertRaises(pc.ConfigError, msg=repr(doc)):
                pc.load_config(self.root)

    def test_command_given_as_one_string_is_split(self):
        put(self.root, ".claude/project-architect/config.json",
            json.dumps({"planner_cmd": "my-planner --model 'big one'",
                        "session_digest_cmd": ["digest", "--today"]}))
        cfg = pc.load_config(self.root)
        self.assertEqual(cfg["planner_cmd"], ["my-planner", "--model", "big one"])
        self.assertEqual(cfg["session_digest_cmd"], ["digest", "--today"])

    def test_state_dir_redirect_and_second_config(self):
        put(self.root, ".claude/project-architect/config.json",
            json.dumps({"state_dir": "./tools/pa state/", "max_moves": 5}))
        put(self.root, "tools/pa state/config.json",
            json.dumps({"max_moves": 9, "state_dir": "somewhere/else"}))
        cfg = pc.load_config(self.root)
        self.assertEqual(cfg["state_dir"], "tools/pa state")
        self.assertEqual(cfg["max_moves"], 9)
        self.assertEqual(pc.state_dir(self.root), Path(self.root) / "tools" / "pa state")
        self.assertEqual(pc.state_rel(self.root, cfg), "tools/pa state")

    def test_state_dir_must_stay_inside_the_project(self):
        for bad in ["/abs/state", "../outside", "~/state", "", ".", "a/../../b", 7, ".git/pa"]:
            put(self.root, ".claude/project-architect/config.json", json.dumps({"state_dir": bad}))
            with self.assertRaises(pc.ConfigError, msg=repr(bad)):
                pc.load_config(self.root)

    def test_environment_pointer_for_projects_without_dot_claude(self):
        os.environ[pc.STATE_DIR_ENV] = "_state"
        put(self.root, "_state/config.json", json.dumps({"keep_runs": 3}))
        put(self.root, ".claude/project-architect/config.json", json.dumps({"keep_runs": 99}))
        cfg = pc.load_config(self.root)
        self.assertEqual(cfg["state_dir"], "_state")
        self.assertEqual(cfg["keep_runs"], 3)
        os.environ[pc.STATE_DIR_ENV] = "../x"
        with self.assertRaises(pc.ConfigError):
            pc.load_config(self.root)

    def test_ensure_state_creates_subdirs_but_no_lock(self):
        sd = pc.ensure_state(self.root)
        self.assertEqual(str(sd), self.state())
        for sub in ("plans", "journal", "backups", "reports", "trash"):
            self.assertTrue(os.path.isdir(self.state(sub)), sub)
        self.assertFalse(os.path.exists(self.state("lock")))
        pc.ensure_state(self.root)  # idempotent

    def test_ensure_state_follows_config(self):
        cfg = pc.load_config(self.root)
        cfg["state_dir"] = "meta/状态"
        sd = pc.ensure_state(self.root, cfg)
        self.assertTrue(os.path.isdir(os.path.join(self.root, "meta", "状态", "journal")))
        self.assertEqual(sd, Path(self.root) / "meta" / "状态")
        self.assertFalse(os.path.exists(os.path.join(self.root, ".claude")))


# ------------------------------------------------------------------- names

class SkipTests(unittest.TestCase):
    def test_skipped(self):
        for rel in [".git", ".git/config", "a/b/.git/HEAD", "node_modules/x/index.js",
                    "pkg/node_modules", "src/__pycache__/m.pyc", ".venv/bin/python",
                    "tools/venv/lib/x.py", ".DS_Store", "notes/.DS_Store", "a/._photo.jpg",
                    "Thumbs.db", "x/desktop.ini", ".claude/project-architect",
                    ".claude/project-architect/journal/1.jsonl", ".Trash/x", "__MACOSX/a",
                    ".GIT/config", "Node_Modules/x", ".ds_store",
                    ".claude/Project-Architect/state.json",
                    "notes/a b.md.pa-tmp-4242", "CLAUDE.md.pa-tmp-1"]:
            self.assertTrue(pc.is_skipped(rel), rel)

    def test_not_skipped(self):
        for rel in ["CLAUDE.md", ".claude/rules/a.md", ".claude/settings.json", ".gitignore",
                    ".github/workflows/ci.yml", "environment/setup.md", "venvs.md",
                    "notes/git/intro.md", "my node_modules notes.md", ".claude/project-architect-old/x",
                    "archive/旧版 v1/说明.md", ".env", "_DS_Store", "",
                    "a.pa-tmp-x", "pa-tmp-1/a.md"]:
            self.assertFalse(pc.is_skipped(rel), rel)

    def test_custom_state_dir(self):
        self.assertTrue(pc.is_skipped("meta/pa/state.json", "meta/pa"))
        self.assertTrue(pc.is_skipped("meta/pa", "meta/pa/"))
        self.assertFalse(pc.is_skipped("meta/pa2/x", "meta/pa"))
        self.assertFalse(pc.is_skipped(".claude/project-architect/x", "meta/pa"))
        self.assertFalse(pc.is_skipped("meta", "meta/pa"))


class NeverListedTests(unittest.TestCase):
    def test_state_repository_data_and_own_temp_files(self):
        for rel in (".git", ".git/config", "sub/.git/HEAD", "vendor/.hg/store", ".svn/x",
                    ".GIT/config", ".claude/project-architect", ".claude/project-architect/trash/x",
                    "notes/a.md.pa-tmp-123"):
            self.assertTrue(pc.never_listed(rel), rel)
        for rel in ("node_modules", "src/__pycache__", ".DS_Store", ".venv", "notes/a.md",
                    ".claude/settings.json", ".gitignore", ""):
            self.assertFalse(pc.never_listed(rel), rel)

    def test_custom_state_dir(self):
        self.assertTrue(pc.never_listed("meta/pa/trash/x", "meta/pa"))
        self.assertFalse(pc.never_listed(".claude/project-architect/x", "meta/pa"))
        # everything never_listed is skipped
        for rel in (".git/config", "meta/pa/x", "a.pa-tmp-9"):
            self.assertTrue(pc.is_skipped(rel, "meta/pa"), rel)


class CredentialTests(unittest.TestCase):
    def test_every_listed_name(self):
        for rel in [".env", ".env.local", ".env.bak.20260101_000000", ".envrc",
                    "certs/server.key", "certs/server.pem", "a.p12", "b.pfx", "release.keystore",
                    "id_rsa", "id_rsa.pub", ".ssh/id_ed25519", "id_ed25519.pub",
                    ".netrc", ".npmrc", ".pypirc", ".mcp.json", "sub/.mcp.json",
                    "credentials.json", "aws_credentials", "my-credential-backup.txt",
                    "client_secret.json", "secrets.yaml", "notes/top-secret plan.md",
                    "service-account.json", "gcp-service-account-prod.json",
                    ".google-sa-key.json", "sa-key.json", "deploy-key.json", "api_key.json"]:
            self.assertTrue(pc.is_credential(rel), rel)

    def test_token_is_a_whole_word(self):
        for rel in ["api.token", "token.json", "token", "my_token.txt", "github-token",
                    "auth token.txt", "TOKEN", "API_TOKEN.txt", "我的token.txt", "x.token.bak",
                    "token/readme.md"]:
            self.assertTrue(pc.is_credential(rel), rel)
        for rel in ["tokenizer.py", "getTokenCount.m", "tokens.json", "detokenize.py",
                    "src/tokenize/lexer.c", "design-tokens/colors.json", "mytoken.txt",
                    "token2.txt", "3token.md"]:
            self.assertFalse(pc.is_credential(rel), rel)

    def test_secret_and_credential_are_whole_words(self):
        for rel in ["secretary-notes.md", "docs/secretariat.md", "credentialing-guide.md"]:
            self.assertFalse(pc.is_credential(rel), rel)
        for rel in [".claude/settings.local.json", "settings.local.json", "my_secret.txt"]:
            self.assertTrue(pc.is_credential(rel), rel)

    def test_config_under_a_dot_directory(self):
        for rel in [".codex/config.toml", ".tool/config.json", ".a/b/c/config.toml",
                    ".claude/config.json", "x/.hidden/config.json", ".Codex/Config.TOML"]:
            self.assertTrue(pc.is_credential(rel), rel)
        for rel in ["config.toml", "config.json", "docs/config.toml", "src/app/config.json",
                    ".codex/settings.toml", ".codex/config.yaml", ".config.json.md"]:
            self.assertFalse(pc.is_credential(rel), rel)

    def test_state_directory_config_is_not_a_credential(self):
        self.assertFalse(pc.is_credential(".claude/project-architect/config.json"))
        self.assertTrue(pc.is_credential(".claude/project-architect/config.json", "meta/pa"))
        self.assertFalse(pc.is_credential(".meta/pa/config.json", ".meta/pa"))
        self.assertTrue(pc.is_credential(".meta/other/config.json", ".meta/pa"))

    def test_case_and_directories(self):
        for rel in [".ENV", "Secret.TXT", "CREDENTIALS.JSON", "ID_RSA", "Server.PEM",
                    "secrets/prod.txt", ".credentials/store.db", "keys/secret-store/a/b.txt"]:
            self.assertTrue(pc.is_credential(rel), rel)

    def test_ordinary_names(self):
        for rel in ["CLAUDE.md", "notes/keyboard.md", "monkey.txt", "README.md", "key.md",
                    "keys.json", "environment.yml", "src/env.py", "package.json",
                    "docs/security.md", "rsa.md", "password-policy.md", "main.pem.md",
                    "报告/关键 结论.docx", ".claude/settings.json", ""]:
            self.assertFalse(pc.is_credential(rel), rel)


# --------------------------------------------------------------- redaction

class RedactTests(unittest.TestCase):
    def gone(self, secret, text, keep=()):
        out = pc.redact(text)
        self.assertNotIn(secret, out, text)
        self.assertIn(pc.REDACTED, out)
        for k in keep:
            self.assertIn(k, out)
        self.assertEqual(pc.redact(out), out, "not idempotent: %r" % text)
        return out

    def same(self, text):
        self.assertEqual(pc.redact(text), text)

    def test_provider_key_prefixes(self):
        secrets = [
            fake("sk-"), fake("sk-ant-api03-"), fake("sk-proj-"), "sk-live-THIS-IS-PRIVATE",
            fake("sk_live_"), fake("pk_test_"), fake("rk_live_"),
            fake("ghp_"), fake("gho_"), fake("ghs_"), fake("github_pat_"), fake("glpat-"),
            "xoxb-" + "1234567890-" * 2 + "aBcDeFgHiJ", fake("xapp-1-"),
            "AKIA" + "ABCDEFGH12345678", "ASIA" + "ZYXWVUTS87654321",
            fake("AIza"), fake("ya29."), fake("hf_"), fake("npm_"), fake("pypi-"),
            fake("tvly-"), fake("gsk_"), fake("r8_"), fake("xai-"), fake("pplx-"),
            "dop_v1_" + "0123456789abcdef" * 4,
            "SG." + "aB3dE5gH7jK9mN1p" + "." + "qR2sT4uV6wX8yZ0aB3dE5",
            "123456789:" + "AAbbCCddEEffGGhhIIjjKKllMMnnOOppQQr",
            "0123456789abcdef" * 2 + "." + "aB3dE5gH7jK9mN1p",
        ]
        for s in secrets:
            self.gone(s, "the value is %s, keep it safe" % s, keep=("the value is", "keep it safe"))
            self.gone(s, '  "x": "%s"' % s)

    def test_bearer_and_basic(self):
        tok = fake("", "q1W2e3R4", 4)
        out = self.gone(tok, "Authorization: Bearer %s\nnext line" % tok,
                        keep=("Authorization: Bearer ", "next line"))
        self.assertIn("Bearer " + pc.REDACTED, out)
        self.gone(tok, "curl -H 'authorization: bearer %s' https://api.example.com" % tok,
                  keep=("https://api.example.com",))
        self.gone("dXNlcjpwYXNzd29yZDEyMw==", "Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==")

    def test_bearer_in_prose_is_left(self):
        self.same("The bearer of this letter is entitled to one coffee.")
        self.same("Use basic authentication for the staging site.")

    def test_assignments_in_every_common_syntax(self):
        v = "p4ssw0rd-Zx9"
        cases = [
            "API_KEY=%s",
            "export GITHUB_TOKEN=%s",
            "export OPENAI_API_KEY=\"%s\"",
            "SECRET_KEY = '%s'",
            '  "api_key": "%s",',
            '{"clientSecret":"%s"}',
            "password: %s",
            "db_password: \"%s\"",
            "DEMO_API_KEY = \"%s\"",
            "X-Api-Key: %s",
            "apiKey: '%s'",
            "accessToken => \"%s\"",
            "refresh_token := %s",
            "API token = %s",
            "passwd=%s",
            "PASSPHRASE=%s",
            "mytool --api-key %s --verbose",
            "mytool --token=%s",
            "auth_token:%s",
        ]
        for c in cases:
            text = "before\n" + (c % v) + "\nafter"
            out = self.gone(v, text, keep=("before", "after"))
            # the name survives, only the value goes
            self.assertEqual(out.count(pc.REDACTED), 1, out)

    def test_short_or_wordy_password_is_still_redacted(self):
        self.gone("hunter2", "password=hunter2")
        self.gone("swordfish", "PASSWORD: swordfish")
        self.gone("correct horse", 'secret = "correct horse"')

    def test_password_starting_with_a_sigil_is_not_taken_for_a_reference(self):
        for v in ["$ecret123!x", "%percent9", "*star*pw1", "$1$abc$defg"]:
            self.gone(v, "password: " + v)
            self.gone(v, 'DB_PASSWORD="%s"' % v)

    def test_references_and_placeholders_are_left(self):
        for text in ["password: $DB_PASSWORD", "password: ${DB_PASSWORD}", "PASSWORD=$(cat pwfile)",
                     "password=%DB_PASSWORD%", 'token: "{{ secrets.TOKEN }}"',
                     '"api_key": "={{ $json.apiKey }}"', "password: ****", "password: xxxxxxxx",
                     'secret: "<paste here>"', "API_KEY=...", "password: your-password",
                     "PASSWORD=${DB_PASSWORD:-fallback}"]:
            self.same(text)

    def test_names_that_only_contain_the_letters(self):
        for text in [
            "keyboard: qwerty-layout9",
            "keywords = alpha2beta3gamma",
            "monkey = banana12345",
            "tokenizer: bert-base-uncased-v2",
            "max_tokens: 4096",
            "token_count = 128000",
            "secretary = Alice Zhang",
            "turkey=istanbul2026",
            "hotkey: ctrl+shift+k9",
        ]:
            self.same(text)

    def test_key_and_token_values_that_are_not_secrets(self):
        for text in [
            "primary_key: id",
            "sort_key = created_at",
            '"key": "ArrowLeft"',
            "key: value",
            "token: one whole word",
            "cache_key = user-profile-page",
            "SSH_KEY=~/.ssh/id_demo",
            "key_file: certs/server.crt",
            "api_key = os.environ[\"API_KEY\"]",
            "apiKey: process.env.API_KEY",
            "token = get_token(user)",
            "API_KEY=${API_KEY}",
            "API_KEY=$API_KEY",
            "api_key: <your-api-key>",
            "password: null",
            "use_token = true",
            "TOKEN=your-token-here",
            "if token == expected_token_value1:",
            "token != other_token_value1",
        ]:
            self.same(text)

    def test_jwt(self):
        jwt = "eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + \
              ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        out = self.gone(jwt, 'DEMO_API_KEY = "%s"' % jwt, keep=("DEMO_API_KEY",))
        self.assertEqual(out, 'DEMO_API_KEY = "%s"' % pc.REDACTED)
        self.gone(jwt, "cookie: session=%s; path=/" % jwt)

    def test_private_key_block(self):
        body = "\n".join(["MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + str(i) for i in range(6)])
        block = "-----BEGIN RSA PRIVATE KEY-----\n" + body + "\n-----END RSA PRIVATE KEY-----"
        out = self.gone("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC3", "intro\n" + block + "\noutro",
                        keep=("intro", "outro"))
        self.assertNotIn("PRIVATE KEY", out)
        one_line = '"private_key": "-----BEGIN PRIVATE KEY-----\\nMIIEvQ%s\\n-----END PRIVATE KEY-----\\n"' \
                   % ("AbC1" * 10)
        self.gone("MIIEvQ", one_line)
        # a block cut off by an excerpt limit is still removed
        self.gone("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC1", "-----BEGIN PRIVATE KEY-----\n" + body)

    def test_url_credentials(self):
        out = self.gone("s3cr3tPw", "postgres://admin:s3cr3tPw@db.example.com:5432/app",
                        keep=("postgres://admin:", "@db.example.com:5432/app"))
        self.assertIn("admin:" + pc.REDACTED + "@", out)

    def test_long_mixed_strings(self):
        for s in ["aZ3kQ9xW2mP7vB4nL8cR1tY6uE5oI0hG", "Xk29LmQz81PaWv73NbTy46RcHd50SfJgUe17Ko",
                  "kLq3Zp8Yt+R2mN5vB7xC9dF1gH4jK6sW0aQeUiOp==",
                  "kLq3Zp8/Yt+R2mN5vB7xC9dF1gH4/jK6sW0aQeUiOp1Zx"]:
            self.gone(s, "found %s in the export" % s, keep=("found", "in the export"))
            self.gone(s, "| name | %s |" % s)

    def test_long_paths_are_not_mangled(self):
        for text in [
            "Projects/Grid-LV/Grid-LV-self-balance/MATLAB/plots/_previews/Fig3_Result_v2.png",
            "/Volumes/Data/Shared Projects/Research2026/ThesisDraftFinalVersion/Chapter3Figures/Fig12b.pdf",
            "notes/2026-01-02_MeetingNotesWithTheWholeTeamAboutQ3Roadmap_v12_final.md",
            "skills/project-architect/references/plan-format.md and scripts/pa_common.py",
            "reports/产品介绍技术讲稿_新用户上手视角_逐页讲解提纲_v2_2026.docx",
            "src/components/UserProfileSettingsPanel/UserProfileSettingsPanelContainer2.tsx",
            "IMG_20260102_123456_HDR_Edited_Final_V2a.jpeg",
            "zzTemplatePreSimulationAnalysis2024aTemplateLibraryV3/README.md",
            "testThatUserCanLoginWith2FAAndRecoverPassword2026",
        ]:
            self.same(text)

    def test_engineering_file_names_are_not_mangled(self):
        # measurement and simulation files: digits, units and mixed case, cut by separators
        for text in [
            "raw/20260904-3_B8_cap5p6uF_u1_src_MSO46B_6ch.csv",
            "run('Ch7_20v3_WorstCase_NoLoad_33u22u.m');",
            "| `raw/20260905_RP1_bigCo1000uF_phi21p9_ilv90_Vio100_src_MSO46B_6ch.csv` | 原始导出 |",
            "20260904_B8_cap5p6uF_u1_src_MSO46B_6ch_INVALID_300ohm_still_on",
            "2026MMDD_v3B_Co0p366uF_R54_ilv90_Vio100_all.mat",
            "theta20deg/res_simD_CiCo1p5uF_SS",
            "R_disturb/Cxi/Cxo/Ra1/Ra2/K_1/T_1/Kp1_all",
            "https://api.example.io/v1/text-to-speech/JBFqnCBsd6RMkjVDRZzb?fmt=mp3",
            "https://tables.example.com/appAbC123dEf456Gh/tblXy7Zw8Vu9Ts0Rq/viwLm1No2Pq3Rs4Tu",
        ]:
            self.same(text)

    def test_generic_key_fields_are_left(self):
        for text in [
            "citation_key: smith2020learning",
            '"citationKey": "zhang2024dab",',
            '"key": "user_id_2",',
            'sessionKey: "chat-42-abc"',
            "keys = set(a1) | b2",
            '"credentials": {',
            'nodeCredentialType: "httpHeaderAuth2"',
            'SA_KEY_FILENAME = "sa-file-2024.json"',
            "token_type: Bearer1234",
            "password_hint: mother2maiden",
            "api_key_env: MY_SERVICE_VAR_1",
            "quantifier tokens: at-least-3, most, majority",
            "Secrets: never commit them",
            "Password: ask the owner in person",
            "Micro-credentials: A global perspective",
        ]:
            self.same(text)

    def test_qualified_and_environment_style_keys(self):
        v = "abc123def456"
        for c in ["STRIPE_KEY=%s", "FOO_BAR_KEY=\"%s\"", "API key: %s", "- access key: `%s`",
                  "**Password:** %s", "**API Key**: %s", "token: `%s`", "`api_key`: %s",
                  "Private key = %s", "licenseKey: '%s'", "?api_key=%s&page=2"]:
            out = self.gone(v, c % v)
            self.assertEqual(out, c % pc.REDACTED)

    def test_labelled_checksums_are_left(self):
        b64 = "VWj7ojd6fTAMGtoxetYkfEz8Y4/+TnK/aB3dE5gH7jK9mN1pQ2/jQ/VsgYCRBedzRwOmUg=="
        for text in ["<checksum>%s</checksum>" % b64, 'etag: "%s"' % b64[:40],
                     "sha256: %s" % b64[:44], "Digest = %s" % b64, '"contentHash": "%s"' % b64[:50]]:
            self.same(text)
        self.gone(b64, "<data>%s</data>" % b64)

    def test_opaque_id_in_a_url_goes_but_the_url_stays(self):
        doc = "1aB3dE5gH7jK9mN1pQ2rS4tU6vW8xY0zA1bC3dE5gH7j"
        out = self.gone(doc, "see https://docs.example.com/document/d/%s/edit?tab=t.0" % doc)
        self.assertEqual(out, "see https://docs.example.com/document/d/%s/edit?tab=t.0" % pc.REDACTED)

    def test_hashes_in_lock_files_are_not_mangled(self):
        sri = "sha512-" + "Oo+0REFV59/rz3gfJNKQiBlwfHaSESl1pcGyABQsnnIfWOFt6JNj5gCog2U6MLZ6qTGjvCBIwx2GbQ=="
        for text in [
            '      "integrity": "%s"' % sri,
            "  integrity %s" % sri,
            "    --hash=sha256:" + "0123456789abcdef" * 4,
            'checksum = "' + "fedcba9876543210" * 4 + '"',
            "golang.org/x/text v0.3.7 h1:olpwvP2KacW1ZWvsR7uQhoyTYvKAupfQrRGBFM352Gk=",
            "commit 3f786850e387550fdab836ed7e6dc881de23001b",
            "session:9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
            "resolved \"https://registry.example.org/pkg/-/pkg-1.2.3.tgz#" + "abcdef0123456789" * 2 + "ab\"",
        ]:
            self.same(text)

    def test_prose_and_rule_text_are_not_mangled(self):
        text = (
            "# Project\n\n"
            "The token rule: `token` is a whole word between separators (`api.token`, `token.json`).\n"
            "- `STATUS.md` — where things stand now; key decisions go to `DECISIONS.md`\n"
            "| Kind | File | Written when |\n|---|---|---|\n| status | `STATUS.md` | a stage ends |\n"
            "Secrets never go into memory files. Record where the secret is kept, not the secret.\n"
            "密钥不要写进记忆文件；口令（password）只记存放位置。\n"
            "Run `python3 scripts/pa_scan.py --root <project> --json <tmp>/scan.json` first.\n"
            "Password policy: at least twelve characters.\n"
        )
        # the last line is the one place a value follows a password-like name
        out = pc.redact(text)
        self.assertEqual(out.split("\n")[:-2], text.split("\n")[:-2])

    def test_idempotent_and_non_strings(self):
        self.assertEqual(pc.redact(""), "")
        self.assertIsNone(pc.redact(None))
        text = "API_KEY=%s and Bearer %s" % (fake("sk-"), fake("", "q1W2e3R4", 4))
        once = pc.redact(text)
        self.assertEqual(pc.redact(once), once)
        self.assertEqual(once.count(pc.REDACTED), 2)

    def test_redaction_keeps_line_count(self):
        text = "a\nAPI_KEY=%s\nb\npassword: hunter2\nc\n" % fake("ghp_")
        self.assertEqual(pc.redact(text).count("\n"), text.count("\n"))

    def test_prefixed_label_and_multiline_yaml_assignments(self):
        cases = [
            ("Note: password: hunter2hunter2", "hunter2hunter2"),
            ("Login: password=hunter2hunter2", "hunter2hunter2"),
            ("Config: API_KEY: Zx81kd92KdLs03mNq7Rt55Yw", "Zx81kd92KdLs03mNq7Rt55Yw"),
            ("database: password: hunter2hunter2 host: db.internal", "hunter2hunter2"),
            ("database:\n  password: hunter2hunter2\n  host: db.internal", "hunter2hunter2"),
            ("service:\n  api_key: Zx81kd92KdLs03mNq7Rt55Yw\n  timeout: 30", "Zx81kd92KdLs03mNq7Rt55Yw"),
            ("production: client_secret: MyRealSecret98765", "MyRealSecret98765"),
            ("Credentials: password: hunter2hunter2", "hunter2hunter2"),
        ]
        for text, secret in cases:
            out = pc.redact(text)
            self.assertNotIn(secret, out, "leaked in %r -> %r" % (text, out))
            self.assertIn(pc.REDACTED, out, "missing redaction in %r -> %r" % (text, out))

    def test_redact_linear_time_on_large_inputs(self):
        size = 2 * 1024 * 1024
        cases = [
            ("one_char", "a" * size),
            ("base64", ("AbCdEf0123456789+/" * (size // 18 + 1))[:size]),
            ("a_colon", "a:" * (size // 2)),
        ]
        for label, text in cases:
            t0 = time.monotonic()
            pc.redact(text)
            dt = time.monotonic() - t0
            self.assertLess(dt, 15.0 if os.name == "nt" else 5.0, "redact() on 2MB %s took %.2fs" % (label, dt))


# ----------------------------------------------------------------- text I/O

class TextIOTests(TmpCase):
    def roundtrip(self, data, edit=None):
        p = put(self.root, "f.txt", data)
        text, enc, nl = pc.read_text(p)
        if edit:
            text = edit(text)
        pc.write_text(p, text, enc, nl)
        return text, enc, nl, raw(p)

    def test_utf8_lf(self):
        data = "标题\nline two\n".encode("utf-8")
        text, enc, nl, out = self.roundtrip(data)
        self.assertEqual((text, enc, nl), ("标题\nline two\n", "utf-8", "\n"))
        self.assertEqual(out, data)

    def test_crlf_is_normalised_on_read_and_restored_on_write(self):
        data = b"one\r\ntwo `old/path.md`\r\nthree\r\n"
        text, enc, nl, out = self.roundtrip(data, lambda t: t.replace("old/path.md", "new/path.md"))
        self.assertEqual(nl, "\r\n")
        self.assertNotIn("\r", text)
        self.assertEqual(out, b"one\r\ntwo `new/path.md`\r\nthree\r\n")

    def test_crlf_untouched_roundtrip_is_byte_exact(self):
        data = b"a\r\nb\r\n\r\nno newline at end"
        self.assertEqual(self.roundtrip(data)[3], data)

    def test_new_lines_added_with_lf_come_out_as_crlf(self):
        data = b"a\r\nb\r\n"
        out = self.roundtrip(data, lambda t: t + "c\nd\r\n")[3]
        self.assertEqual(out, b"a\r\nb\r\nc\r\nd\r\n")

    def test_old_mac_cr(self):
        data = b"a\rb\rc"
        text, enc, nl, out = self.roundtrip(data)
        self.assertEqual((text, nl), ("a\nb\nc", "\r"))
        self.assertEqual(out, data)

    def test_mixed_line_endings_are_kept_verbatim(self):
        data = b"a\r\nb\nc\r\nd\r\n"
        text, enc, nl, out = self.roundtrip(data, lambda t: t.replace("b", "B"))
        self.assertEqual(nl, "")
        self.assertEqual(out, b"a\r\nB\nc\r\nd\r\n")
        self.assertEqual(pc.dominant_newline(text), "\r\n")

    def test_dominant_newline(self):
        self.assertEqual(pc.dominant_newline("no breaks"), "\n")
        self.assertEqual(pc.dominant_newline("a\nb\nc\r\n"), "\n")
        self.assertEqual(pc.dominant_newline("a\r\nb\r\nc\n"), "\r\n")
        self.assertEqual(pc.dominant_newline("a\rb\rc\n"), "\r")

    def test_utf8_bom_is_kept(self):
        data = b"\xef\xbb\xbf" + "名字,value\r\n".encode("utf-8")
        text, enc, nl, out = self.roundtrip(data, lambda t: t.replace("value", "v2"))
        self.assertEqual(enc, "utf-8-sig")
        self.assertFalse(text.startswith("\ufeff"))
        self.assertEqual(out, b"\xef\xbb\xbf" + "名字,v2\r\n".encode("utf-8"))

    def test_legacy_encoding_survives_an_ascii_edit(self):
        gbk = "% 读取数据\nload('data/raw.mat');\n% 结束\n".encode("gbk")
        with self.assertRaises(UnicodeDecodeError):
            gbk.decode("utf-8")
        text, enc, nl, out = self.roundtrip(gbk, lambda t: t.replace("data/raw.mat", "keep/raw.mat"))
        self.assertEqual(enc, "latin-1")
        self.assertEqual(out, gbk.replace(b"data/raw.mat", b"keep/raw.mat"))
        self.assertEqual(out.decode("gbk"), "% 读取数据\nload('keep/raw.mat');\n% 结束\n")

    def test_legacy_encoding_with_crlf(self):
        data = "% caf\xe9\r\nx = 1;\r\n".encode("latin-1")
        text, enc, nl, out = self.roundtrip(data)
        self.assertEqual((enc, nl), ("latin-1", "\r\n"))
        self.assertEqual(out, data)

    def test_unencodable_text_raises_and_leaves_the_file_alone(self):
        gbk = "% 注释\nx\n".encode("gbk")
        p = put(self.root, "legacy.m", gbk)
        text, enc, nl = pc.read_text(p)
        with self.assertRaises(UnicodeEncodeError):
            pc.write_text(p, text + "新路径\n", enc, nl)
        self.assertEqual(raw(p), gbk)
        self.assertEqual(os.listdir(self.root), ["legacy.m"])

    def test_read_missing_file_raises(self):
        with self.assertRaises(OSError):
            pc.read_text(os.path.join(self.root, "nope.md"))

    def test_write_creates_a_new_file_and_leaves_no_temp(self):
        p = os.path.join(self.root, "新 文件.md")
        pc.write_text(p, "# 标题\n", "utf-8", "\n")
        self.assertEqual(raw(p), "# 标题\n".encode("utf-8"))
        self.assertEqual(os.listdir(self.root), ["新 文件.md"])

    @unittest.skipIf(os.name == "nt", "Windows has no permission bits")
    def test_write_keeps_permission_bits(self):
        p = put(self.root, "run.sh", "#!/bin/sh\n", mode=0o750)
        pc.write_text(p, "#!/bin/sh\necho hi\n")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o750)

    def test_write_through_a_symlink_keeps_the_link(self):
        real = put(self.root, "AGENTS.md", "rules\n")
        link = os.path.join(self.root, "CLAUDE.md")
        os.symlink("AGENTS.md", link)
        pc.write_text(link, "rules v2\n")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link), "AGENTS.md")
        self.assertEqual(raw(real), b"rules v2\n")

    def test_write_keeps_hard_links_joined(self):
        a = put(self.root, "a.md", "one\n")
        b = os.path.join(self.root, "b.md")
        os.link(a, b)
        pc.write_text(a, "two\n")
        self.assertEqual(raw(b), b"two\n")
        self.assertTrue(os.path.samefile(a, b))

    def test_is_text_file(self):
        self.assertTrue(pc.is_text_file(put(self.root, "a.md", "hello\n")))
        self.assertTrue(pc.is_text_file(put(self.root, "empty.txt", "")))
        self.assertTrue(pc.is_text_file(put(self.root, "main.c", "int main(void){return 0;}\n")))
        self.assertTrue(pc.is_text_file(put(self.root, "Makefile", "all:\n\techo hi\n")))
        self.assertTrue(pc.is_text_file(put(self.root, "legacy.m", "% 注释\n".encode("gbk"))))
        self.assertTrue(pc.is_text_file(put(self.root, "中文 名.tex", "\\input{a}\n")))
        self.assertFalse(pc.is_text_file(put(self.root, "img.dat2", b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")))
        self.assertFalse(pc.is_text_file(put(self.root, "model.slx", "PK looks like text")))
        self.assertFalse(pc.is_text_file(put(self.root, "doc.PDF", "%PDF-1.4 text only")))
        self.assertFalse(pc.is_text_file(put(self.root, "ctrl.txt", b"\x01\x02\x03\x04" * 50)))
        self.assertFalse(pc.is_text_file(os.path.join(self.root, "missing.md")))
        self.assertFalse(pc.is_text_file(self.root))
        big = put(self.root, "big.md", "x" * 2000)
        self.assertFalse(pc.is_text_file(big, max_bytes=1999))
        self.assertTrue(pc.is_text_file(big, max_bytes=2000))
        utf16 = put(self.root, "u16.txt", "hello".encode("utf-16"))
        self.assertFalse(pc.is_text_file(utf16))


# -------------------------------------------------------------------- paths

class PathTests(TmpCase):
    def test_norm_rel(self):
        self.assertEqual(pc.norm_rel("a/b.md"), "a/b.md")
        self.assertEqual(pc.norm_rel("./a//b/"), "a/b")
        self.assertEqual(pc.norm_rel("草稿 v2/说明.md"), "草稿 v2/说明.md")
        for bad in ["", ".", "./", "/abs/x", "~/x", "../x", "a/../b", "a/..", "C:\\x", "C:/x",
                    "a\0b", None, 3, ["a"]]:
            self.assertIsNone(pc.norm_rel(bad), repr(bad))

    def test_join_rel(self):
        self.assertEqual(pc.join_rel("", "a/b.md"), "a/b.md")
        self.assertEqual(pc.join_rel("docs", "img/x.png"), "docs/img/x.png")
        self.assertEqual(pc.join_rel("docs/sub", "../x.md"), "docs/x.md")
        self.assertEqual(pc.join_rel("P/unit", "../Thesis/Figs/"), "P/Thesis/Figs")
        self.assertEqual(pc.join_rel("docs", "./a.md"), "docs/a.md")
        self.assertIsNone(pc.join_rel("", "../x.md"))
        self.assertIsNone(pc.join_rel("docs", "../../x.md"))
        self.assertIsNone(pc.join_rel("docs", "/abs"))
        self.assertIsNone(pc.join_rel("docs", "~/x"))
        self.assertIsNone(pc.join_rel("docs", ".."))
        self.assertIsNone(pc.join_rel("", ""))

    def test_rel_of(self):
        self.assertEqual(pc.rel_of(self.root, os.path.join(self.root, "a", "b c.md")), "a/b c.md")
        self.assertEqual(pc.rel_of(self.root, "a/./b.md"), "a/b.md")
        self.assertIsNone(pc.rel_of(self.root, self.root))
        self.assertIsNone(pc.rel_of(self.root, self.root + "-other/x"))
        self.assertIsNone(pc.rel_of(self.root, os.path.dirname(self.root)))

    def test_inside_root_existing_and_future_paths(self):
        put(self.root, "notes/a b.md", "x")
        self.assertTrue(pc.inside_root(self.root, "notes/a b.md"))
        self.assertTrue(pc.inside_root(self.root, os.path.join(self.root, "notes", "a b.md")))
        self.assertTrue(pc.inside_root(self.root, "notes/new.md"))
        self.assertTrue(pc.inside_root(self.root, "归档/2026/深/更深/file.md"))
        self.assertTrue(pc.inside_root(self.root, "notes/../notes/a b.md"))

    def test_inside_root_rejects_escapes(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        put(outside, "theirs.md", "x")
        self.assertFalse(pc.inside_root(self.root, "../outside/theirs.md"))
        self.assertFalse(pc.inside_root(self.root, "notes/../../outside/x"))
        self.assertFalse(pc.inside_root(self.root, os.path.join(outside, "theirs.md")))
        self.assertFalse(pc.inside_root(self.root, "/etc/hosts"))
        self.assertFalse(pc.inside_root(self.root, ""))
        self.assertFalse(pc.inside_root(self.root, "a\0b"))
        # a sibling whose name merely starts with the root's name
        sibling = self.root + "-evil"
        os.makedirs(sibling)
        self.assertFalse(pc.inside_root(self.root, os.path.join(sibling, "x.md")))

    def test_inside_root_and_the_root_itself(self):
        self.assertFalse(pc.inside_root(self.root, "."))
        self.assertFalse(pc.inside_root(self.root, self.root))
        self.assertTrue(pc.inside_root(self.root, ".", allow_root=True))

    def test_symlinked_directory_leaving_the_root(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        put(outside, "theirs.md", "x")
        os.symlink(outside, os.path.join(self.root, "shared"))
        self.assertFalse(pc.inside_root(self.root, "shared/theirs.md"))
        self.assertFalse(pc.inside_root(self.root, "shared/new/deeper/file.md"))
        self.assertFalse(pc.inside_root(self.root, "shared"))
        # the link itself is an entry of the project
        self.assertTrue(pc.inside_root(self.root, "shared", follow=False))
        # ... but nothing reached through it is
        self.assertFalse(pc.inside_root(self.root, "shared/theirs.md", follow=False))

    def test_symlinked_directory_staying_inside(self):
        put(self.root, "real/a.md", "x")
        os.symlink("real", os.path.join(self.root, "alias"))
        self.assertTrue(pc.inside_root(self.root, "alias/a.md"))
        self.assertTrue(pc.inside_root(self.root, "alias/new.md"))

    def test_file_symlink_and_dangling_symlink(self):
        outside = put(self.tmp, "out.md", "x")
        os.symlink(outside, os.path.join(self.root, "link.md"))
        os.symlink(os.path.join(self.tmp, "gone.md"), os.path.join(self.root, "dangling.md"))
        os.symlink("nowhere.md", os.path.join(self.root, "dangling-inside.md"))
        self.assertFalse(pc.inside_root(self.root, "link.md"))
        self.assertTrue(pc.inside_root(self.root, "link.md", follow=False))
        self.assertFalse(pc.inside_root(self.root, "dangling.md"))
        self.assertTrue(pc.inside_root(self.root, "dangling-inside.md"))

    def test_root_reached_through_a_symlink(self):
        alias = os.path.join(self.tmp, "alias-root")
        os.symlink(self.root, alias)
        put(self.root, "a.md", "x")
        self.assertTrue(pc.inside_root(alias, "a.md"))
        self.assertTrue(pc.inside_root(alias, os.path.join(self.root, "a.md")))
        self.assertTrue(pc.inside_root(self.root, os.path.join(alias, "a.md")))


# ------------------------------------------- JSON, hashing, run ids, lock

class StateFileTests(TmpCase):
    def test_sha1_file(self):
        p = put(self.root, "a 文件.bin", b"abc")
        self.assertEqual(pc.sha1_file(p), "a9993e364706816aba3e25717850c26c9cd0d89d")
        self.assertEqual(pc.sha1_file(put(self.root, "e", b"")),
                         "da39a3ee5e6b4b0d3255bfef95601890afd80709")
        with self.assertRaises(OSError):
            pc.sha1_file(os.path.join(self.root, "missing"))

    def test_atomic_write_json_roundtrip(self):
        p = os.path.join(self.root, "deep", "更深", "state.json")
        data = {"run": "20260102-030405", "名字": ["a", 1, None], "nested": {"x": True}}
        pc.atomic_write_json(p, data)
        self.assertEqual(pc.read_json(p), data)
        self.assertIn("名字", raw(p).decode("utf-8"))
        self.assertTrue(raw(p).endswith(b"\n"))
        self.assertEqual(os.listdir(os.path.dirname(p)), ["state.json"])
        pc.atomic_write_json(p, {"v": 2})
        self.assertEqual(pc.read_json(p), {"v": 2})
        self.assertEqual(os.listdir(os.path.dirname(p)), ["state.json"])

    def test_atomic_write_json_failure_keeps_the_old_file(self):
        p = os.path.join(self.root, "pending.json")
        pc.atomic_write_json(p, {"questions": [1]})
        with self.assertRaises(TypeError):
            pc.atomic_write_json(p, {"bad": object()})
        self.assertEqual(pc.read_json(p), {"questions": [1]})
        self.assertEqual(os.listdir(self.root), ["pending.json"])

    def test_read_json_missing_gives_default(self):
        self.assertIsNone(pc.read_json(os.path.join(self.root, "nope.json")))
        self.assertEqual(pc.read_json(os.path.join(self.root, "nope.json"), {"a": 1}), {"a": 1})

    def test_read_json_malformed_raises_instead_of_defaulting(self):
        p = put(self.root, "pending.json", '{"questions": [1, 2]}\n<!-- junk appended -->')
        with self.assertRaises(ValueError) as cm:
            pc.read_json(p, default={})
        self.assertIn("pending.json", str(cm.exception))

    def test_jsonl_append_and_read(self):
        p = os.path.join(self.root, "journal", "20260102-030405.jsonl")
        self.assertEqual(pc.read_jsonl(p), [])
        pc.append_jsonl(p, {"step": 1, "op": "move", "from": "草稿 v2.md"})
        pc.append_jsonl(p, {"step": 2, "op": "edit", "text": "line1\nline2"})
        self.assertEqual(len(raw(p).splitlines()), 2)
        self.assertEqual(pc.read_jsonl(p), [{"step": 1, "op": "move", "from": "草稿 v2.md"},
                                            {"step": 2, "op": "edit", "text": "line1\nline2"}])

    def test_jsonl_truncated_last_line_is_dropped(self):
        p = put(self.root, "j.jsonl", '{"step": 1}\n{"step": 2}\n{"step": 3, "op": "mo')
        self.assertEqual(pc.read_jsonl(p), [{"step": 1}, {"step": 2}])

    def test_jsonl_damage_in_the_middle_raises(self):
        p = put(self.root, "j.jsonl", '{"step": 1}\n{"step": 2,\n{"step": 3}\n')
        with self.assertRaises(ValueError):
            pc.read_jsonl(p)

    def test_run_id_format_and_uniqueness(self):
        ids = [pc.new_run_id() for _ in range(5)]
        for rid in ids:
            self.assertRegex(rid, r"^\d{8}-\d{6}$")
            self.assertTrue(pc.RUN_ID_RE.match(rid))
            time.strptime(rid, "%Y%m%d-%H%M%S")
        self.assertEqual(len(set(ids)), 5)
        self.assertEqual(ids, sorted(ids))

    def test_run_id_skips_ids_already_on_disk(self):
        first = pc.new_run_id(self.root)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".claude")), "must not create state")
        t = time.mktime(time.strptime(first, "%Y%m%d-%H%M%S"))
        nxt = [time.strftime("%Y%m%d-%H%M%S", time.localtime(t + i)) for i in (1, 2, 3, 4, 5)]
        put(self.root, ".claude/project-architect/journal/%s.jsonl" % nxt[0], "")
        put(self.root, ".claude/project-architect/plans/%s.json" % nxt[1], "{}")
        os.makedirs(self.state("backups", nxt[2]))
        os.makedirs(self.state("trash", nxt[3]))
        self.assertEqual(pc.new_run_id(self.root), nxt[4])

    def test_run_id_strictly_greater_than_existing_and_state_json(self):
        saved_ts = pc._last_run_ts[0]
        saved_ids = set(pc._issued_run_ids)
        try:
            now = int(time.time())
            future_disk = time.strftime("%Y%m%d-%H%M%S", time.localtime(now + 60))
            put(self.root, ".claude/project-architect/plans/%s.json" % future_disk, "{}")
            # Simulate a fresh process whose in-memory _last_run_ts is 0
            pc._last_run_ts[0] = 0
            pc._issued_run_ids.clear()
            got1 = pc.new_run_id(self.root)
            self.assertGreater(got1, future_disk)

            future_state = time.strftime("%Y%m%d-%H%M%S", time.localtime(now + 120))
            pc.atomic_write_json(self.state("state.json"), {"last_run": future_state})
            pc._last_run_ts[0] = 0
            pc._issued_run_ids.clear()
            got2 = pc.new_run_id(self.root)
            self.assertGreater(got2, future_state)
        finally:
            pc._last_run_ts[0] = saved_ts
            pc._issued_run_ids.clear()
            pc._issued_run_ids.update(saved_ids)

    def test_now_iso(self):
        time.strptime(pc.now_iso(), "%Y-%m-%dT%H:%M:%S")


class LockTests(TmpCase):
    def owner(self):
        return pc.read_json(self.state("lock", "owner.json"))

    def test_acquire_then_second_attempt_fails(self):
        self.assertTrue(pc.acquire_lock(self.root))
        self.assertTrue(os.path.isdir(self.state("lock")))
        self.assertEqual(self.owner()["pid"], os.getpid())
        self.assertFalse(pc.acquire_lock(self.root))
        self.assertTrue(pc.release_lock(self.root))
        self.assertFalse(os.path.exists(self.state("lock")))
        self.assertFalse(pc.release_lock(self.root))
        self.assertTrue(pc.acquire_lock(self.root))
        pc.release_lock(self.root)

    def test_lock_held_by_another_live_process_is_respected(self):
        self.assertTrue(pc.acquire_lock(self.root))
        o = self.owner()
        o["pid"] = os.getppid()          # alive, and not us
        pc.atomic_write_json(self.state("lock", "owner.json"), o)
        self.assertFalse(pc.acquire_lock(self.root))
        self.assertFalse(pc.release_lock(self.root), "must not release someone else's lock")
        self.assertTrue(os.path.isdir(self.state("lock")))
        self.assertTrue(pc.release_lock(self.root, force=True))

    def test_stale_after_three_hours(self):
        self.assertEqual(pc.LOCK_STALE_SECONDS, 3 * 3600)
        self.assertTrue(pc.acquire_lock(self.root))
        o = self.owner()
        o["pid"] = os.getppid()
        o["started"] = time.time() - (3 * 3600 - 60)
        pc.atomic_write_json(self.state("lock", "owner.json"), o)
        self.assertFalse(pc.acquire_lock(self.root), "2h59m is not stale")
        o["started"] = time.time() - (3 * 3600 + 60)
        pc.atomic_write_json(self.state("lock", "owner.json"), o)
        self.assertTrue(pc.acquire_lock(self.root), "3h01m is stale")
        self.assertEqual(self.owner()["pid"], os.getpid())
        self.assertEqual(sorted(set(os.listdir(self.state())) - {"lock-guard"}), ["lock"])
        pc.release_lock(self.root)

    def test_lock_of_a_dead_process_is_taken_over(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertTrue(pc.acquire_lock(self.root))
        o = self.owner()
        o["pid"] = child.pid
        pc.atomic_write_json(self.state("lock", "owner.json"), o)
        self.assertTrue(pc.acquire_lock(self.root))
        pc.release_lock(self.root)

    def test_lock_without_owner_file_uses_directory_age(self):
        os.makedirs(self.state("lock"))
        self.assertFalse(pc.acquire_lock(self.root))
        old = time.time() - 4 * 3600
        os.utime(self.state("lock"), (old, old))
        self.assertTrue(pc.acquire_lock(self.root))
        pc.release_lock(self.root)

    def test_lock_in_configured_state_dir(self):
        cfg = pc.load_config(self.root)
        cfg["state_dir"] = "meta/pa"
        self.assertTrue(pc.acquire_lock(self.root, cfg))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "meta", "pa", "lock")))
        self.assertTrue(pc.release_lock(self.root, cfg))

    def test_two_processes_only_one_wins(self):
        code = ("import sys; sys.path.insert(0, %r); import pa_common as pc; "
                "print(int(pc.acquire_lock(%r))); import time; time.sleep(1.5)"
                % (str(SCRIPTS), self.root))
        procs = [subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE)
                 for _ in range(4)]
        results = [int(p.communicate()[0].decode().strip()) for p in procs]
        self.assertEqual(sum(results), 1, results)


# -------------------------------------------------------------------- globs

class GlobTests(unittest.TestCase):
    def yes(self, pat, rel, **kw):
        self.assertTrue(pc.glob_match(pat, rel, **kw), "%r should match %r" % (pat, rel))

    def no(self, pat, rel, **kw):
        self.assertFalse(pc.glob_match(pat, rel, **kw), "%r should not match %r" % (pat, rel))

    def test_double_star_matches_zero_or_more_segments(self):
        self.yes("**/STATUS.md", "STATUS.md")
        self.yes("**/STATUS.md", "a/b/STATUS.md")
        self.yes("**/*.bib", "refs.bib")
        self.yes("**/*.bib", "sub/refs.bib")
        self.yes("docs/**/a.md", "docs/a.md")
        self.yes("docs/**/a.md", "docs/x/y/a.md")
        self.no("docs/**/a.md", "other/a.md")
        self.yes("docs/**", "docs/x/y.md")
        self.yes("docs/**", "docs")
        self.no("docs/**", "docs2/x")
        self.yes("**", "anything/at/all.md")
        self.yes("a/**/b/**/c.txt", "a/b/c.txt")
        self.yes("a/**/b/**/c.txt", "a/1/b/2/3/c.txt")
        self.yes("a/**/**/b", "a/b")
        self.yes("**/**/x.md", "x.md")
        self.no("a/**/**/**/**/**/**/b", "a/" + "x/" * 200 + "c")     # and returns at once

    def test_star_and_question_stay_inside_a_segment(self):
        self.yes("docs/*.md", "docs/a.md")
        self.no("docs/*.md", "docs/sub/a.md", ancestors=False)
        self.no("docs/*.md", "docs/sub/a.md")
        self.yes("data/v?/raw.csv", "data/v2/raw.csv")
        self.no("data/v?/raw.csv", "data/v10/raw.csv")
        self.yes("report_[0-9][0-9].pdf", "report_07.pdf")
        self.no("report_[0-9][0-9].pdf", "report_7a.pdf")
        self.yes("[!_]*.md", "a.md")
        self.no("[!_]*.md", "_a.md")

    def test_pattern_without_slash_matches_at_any_depth(self):
        self.yes("*.pdf", "a.pdf")
        self.yes("*.pdf", "deep/er/a.pdf")
        self.yes("STATUS.md", "unit/STATUS.md")
        self.yes("__pycache__", "src/pkg/__pycache__")
        self.yes("__pycache__/", "src/pkg/__pycache__/m.cpython-311.pyc")
        self.yes("*", "x")
        self.yes("*", "a/b/.hidden")
        self.no("*.pdf", "a.pdf.txt")

    def test_pattern_with_slash_is_anchored(self):
        self.yes("docs/a.md", "docs/a.md")
        self.no("docs/a.md", "x/docs/a.md")
        self.yes("/*.pdf", "a.pdf")
        self.no("/*.pdf", "sub/a.pdf")
        self.yes("./docs/a.md", "./docs/a.md")

    def test_directory_patterns_cover_their_contents(self):
        for pat in ["sources/raw", "sources/raw/", "sources/raw/**"]:
            self.yes(pat, "sources/raw")
            self.yes(pat, "sources/raw/")
            self.yes(pat, "sources/raw/a.csv")
            self.yes(pat, "sources/raw/deep/er/a.csv")
            self.no(pat, "sources/rawdata/a.csv")
            self.no(pat, "sources")
        self.yes("archive", "archive/2025/old.md")
        self.no("sources/raw", "sources/raw/a.csv", ancestors=False)
        self.yes("sources/raw", "sources/raw", ancestors=False)

    def test_case_sensitivity(self):
        self.no("claude.md", "CLAUDE.md")
        self.yes("claude.md", "CLAUDE.md", case_sensitive=False)
        self.no("_legacy*", "_Legacy_x")
        self.yes("_legacy*", "_Legacy_x/old.m", case_sensitive=False)
        self.yes("**/status.MD", "Unit/STATUS.md", case_sensitive=False)

    def test_spaces_cjk_and_unicode_forms(self):
        self.yes("草稿 v*.md", "归档/草稿 v2.md")
        self.yes("_归档_/**", "_归档_/旧/说明.md")
        self.yes("My Notes/*.md", "My Notes/plan 2026.md")
        import unicodedata
        nfd = unicodedata.normalize("NFD", "résumé.pdf")
        nfc = unicodedata.normalize("NFC", "résumé.pdf")
        self.assertNotEqual(nfd, nfc)
        self.yes(nfc, "docs/" + nfd)
        self.yes("docs/" + nfd, "docs/" + nfc)

    def test_braces(self):
        self.yes("*.{pdf,docx}", "a.docx")
        self.yes("*.{pdf,docx}", "x/a.pdf")
        self.no("*.{pdf,docx}", "a.md")
        self.yes("{build,dist}/**", "dist/a.js")

    def test_regex_characters_are_literal(self):
        self.yes("a+b (1).md", "a+b (1).md")
        self.no("a.md", "aXmd")
        self.yes("v1.2/$x^.txt", "v1.2/$x^.txt")

    def test_degenerate_input(self):
        self.no("", "a.md")
        self.no("*.md", "")
        self.no("/", "a")
        self.no(None, "a")
        self.no("*.md", None)

    def test_glob_match_any(self):
        pats = ["*.pdf", "docs/**", "*"]
        self.assertEqual(pc.glob_match_any(pats, "docs/a.md"), "docs/**")
        self.assertEqual(pc.glob_match_any(pats, "x.pdf"), "*.pdf")
        self.assertEqual(pc.glob_match_any(pats, "x.txt"), "*")
        self.assertIsNone(pc.glob_match_any(["*.pdf"], "x.txt"))
        self.assertIsNone(pc.glob_match_any([], "x.txt"))


# ------------------------------------------------------------------ walking

class ScopedGlobTests(unittest.TestCase):
    def test_glob_applies_below_its_scope_only(self):
        pairs = [("data/raw/", "units/a"), ("*.aux", ""), ("build", "units/b")]
        m = pc.scoped_glob_match
        self.assertEqual(m(pairs, "units/a/data/raw"), "data/raw/")
        self.assertEqual(m(pairs, "units/a/data/raw/x.csv"), "data/raw/")
        self.assertIsNone(m(pairs, "data/raw/x.csv"))               # the root's data/raw is not meant
        self.assertIsNone(m(pairs, "units/a"))                      # the scope itself is not below it
        self.assertEqual(m(pairs, "units/a/paper/main.aux"), "*.aux")
        self.assertEqual(m(pairs, "units/b/x/build/o.bin"), "build")
        self.assertIsNone(m(pairs, "units/c/build"))
        self.assertIsNone(m(pairs, "units/ab/data/raw"))            # a longer sibling name

    def test_options_are_those_of_glob_match(self):
        pairs = [("Raw/", "Units/A")]
        self.assertIsNone(pc.scoped_glob_match(pairs, "units/a/raw/x"))
        self.assertEqual(pc.scoped_glob_match(pairs, "units/a/raw/x", case_sensitive=False), "Raw/")
        self.assertIsNone(pc.scoped_glob_match(pairs, "Units/A/Raw/x", ancestors=False))
        self.assertEqual(pc.scoped_glob_match(pairs, "Units/A/Raw", ancestors=False), "Raw/")
        self.assertIsNone(pc.scoped_glob_match([], "a"))
        self.assertIsNone(pc.scoped_glob_match(pairs, None))


class WalkTests(TmpCase):
    def build(self):
        r = self.root
        put(r, "CLAUDE.md", "# rules\n")
        put(r, "草稿 v2.md", "x")
        put(r, "notes/a b.md", "x")
        put(r, "notes/深 层/笔记.md", "x")
        os.makedirs(os.path.join(r, "papers"))                       # empty directory
        put(r, ".git/config", "x")
        put(r, "node_modules/pkg/index.js", "x")
        put(r, "src/__pycache__/m.pyc", "x")
        put(r, ".venv/pyvenv.cfg", "x")
        put(r, "tools/myenv/pyvenv.cfg", "x")
        put(r, "tools/myenv/lib/site.py", "x")
        put(r, "tools/run.py", "x")
        put(r, ".DS_Store", "x")
        put(r, "notes/._a b.md", "x")
        put(r, ".claude/project-architect/state.json", "{}")
        put(r, ".claude/rules/style.md", "x")
        put(r, ".env", "SECRET=1")
        outside = os.path.join(self.tmp, "outside")
        put(outside, "theirs.md", "x")
        os.symlink("CLAUDE.md", os.path.join(r, "AGENTS.md"))        # file link
        os.symlink("notes", os.path.join(r, "notes-link"))           # dir link, inside
        os.symlink(outside, os.path.join(r, "shared"))               # dir link, outside
        os.symlink("gone.md", os.path.join(r, "dangling.md"))        # broken link
        return r

    def test_files_and_symlinks(self):
        r = self.build()
        ents = list(pc.iter_entries(r))
        got = {e.rel: e for e in ents}
        self.assertEqual(sorted(got), sorted([
            ".claude/rules/style.md", ".env", "AGENTS.md", "CLAUDE.md", "dangling.md",
            "notes-link", "notes/a b.md", "notes/深 层/笔记.md", "shared", "tools/run.py",
            "草稿 v2.md"]))
        self.assertEqual(len(ents), len(got), "an entry was yielded twice")
        for rel, target in [("AGENTS.md", "CLAUDE.md"), ("notes-link", "notes"),
                            ("dangling.md", "gone.md"),
                            ("shared", os.path.join(self.tmp, "outside"))]:
            self.assertEqual(got[rel].kind, "symlink", rel)
            self.assertEqual(got[rel].target, target)
        self.assertEqual(got["CLAUDE.md"].kind, "file")
        self.assertEqual(got["CLAUDE.md"].size, len("# rules\n"))
        self.assertEqual(got["CLAUDE.md"].mtime_ns, os.lstat(os.path.join(r, "CLAUDE.md")).st_mtime_ns)
        self.assertIsNone(got["CLAUDE.md"].target)
        rel, kind, size, mtime_ns, target = got["草稿 v2.md"]      # unpacks as a tuple
        self.assertEqual((rel, kind, size), ("草稿 v2.md", "file", 1))

    def test_symlinks_are_never_followed(self):
        r = self.build()
        rels = [e.rel for e in pc.iter_entries(r, dirs=True)]
        self.assertFalse([x for x in rels if x.startswith("shared/")])
        self.assertFalse([x for x in rels if x.startswith("notes-link/")])

    def test_symlink_loop_terminates(self):
        r = self.build()
        os.symlink("..", os.path.join(r, "notes", "up"))
        os.symlink(r, os.path.join(r, "notes", "abs-up"))
        rels = [e.rel for e in pc.iter_entries(r, dirs=True)]
        self.assertIn("notes/up", rels)
        self.assertEqual(len(rels), len(set(rels)))

    def test_dirs_option_shows_empty_directories(self):
        r = self.build()
        self.assertNotIn("papers", [e.rel for e in pc.iter_entries(r)])
        ents = list(pc.iter_entries(r, dirs=True))
        kinds = {e.rel: e.kind for e in ents}
        self.assertEqual(kinds["papers"], "dir")
        self.assertEqual(kinds["notes/深 层"], "dir")
        self.assertEqual(kinds[".claude"], "dir")
        for gone in [".git", "node_modules", "src/__pycache__", ".venv", "tools/myenv",
                     ".claude/project-architect"]:
            self.assertNotIn(gone, kinds)
        rels = [e.rel for e in ents]
        self.assertLess(rels.index("notes"), rels.index("notes/a b.md"))

    def test_order_is_stable(self):
        r = self.build()
        a = [e.rel for e in pc.iter_entries(r, dirs=True)]
        b = [e.rel for e in pc.iter_entries(r, dirs=True)]
        self.assertEqual(a, b)
        files = [e.rel for e in pc.iter_entries(r) if "/" not in e.rel]
        self.assertEqual(files, sorted(files))

    def test_configured_state_dir_is_skipped(self):
        r = self.build()
        put(r, "meta/pa/state.json", "{}")
        put(r, "meta/keep.md", "x")
        cfg = pc.load_config(r)
        cfg["state_dir"] = "meta/pa"
        rels = [e.rel for e in pc.iter_entries(r, cfg)]
        self.assertIn("meta/keep.md", rels)
        self.assertNotIn("meta/pa/state.json", rels)
        self.assertIn(".claude/project-architect/state.json", rels)

    def test_nested_repos(self):
        r = self.build()
        put(r, "vendor/upstream/.git/HEAD", "x")
        put(r, "vendor/upstream/README.md", "x")
        put(r, "vendor/upstream/sub/module/.git", "gitdir: ../../.git/modules/m")   # submodule
        put(r, "vendor/upstream/sub/module/a.c", "x")
        put(r, "mirror 镜像/.git", "gitdir: /elsewhere")                           # worktree file
        put(r, "mirror 镜像/doc.md", "x")
        put(r, "node_modules/dep/.git/HEAD", "x")
        self.assertEqual(pc.nested_repos(r), ["mirror 镜像", "vendor/upstream"])
        repos = pc.nested_repos(r)
        self.assertTrue(pc.in_nested_repo("vendor/upstream", repos))
        self.assertTrue(pc.in_nested_repo("vendor/upstream/sub/module/a.c", repos))
        self.assertTrue(pc.in_nested_repo("mirror 镜像/doc.md", repos))
        self.assertFalse(pc.in_nested_repo("vendor/upstream2/x", repos))
        self.assertFalse(pc.in_nested_repo("vendor", repos))
        self.assertFalse(pc.in_nested_repo("notes/a b.md", repos))
        self.assertFalse(pc.in_nested_repo("x", []))
        # default: contents are listed; nested=False: not entered
        all_rels = [e.rel for e in pc.iter_entries(r)]
        self.assertIn("vendor/upstream/README.md", all_rels)
        self.assertNotIn("vendor/upstream/.git/HEAD", all_rels)
        outer = [e.rel for e in pc.iter_entries(r, dirs=True, nested=False)]
        self.assertIn("vendor/upstream", outer)
        self.assertNotIn("vendor/upstream/README.md", outer)
        self.assertNotIn("mirror 镜像/doc.md", outer)

    def test_root_with_its_own_git_is_not_a_nested_repo(self):
        r = self.build()
        self.assertEqual(pc.nested_repos(r), [])

    def test_unreadable_directory_is_skipped(self):
        r = self.build()
        put(r, "locked/a.md", "x")
        os.chmod(os.path.join(r, "locked"), 0)
        try:
            if os.access(os.path.join(r, "locked"), os.R_OK):
                self.skipTest("running with privileges that ignore permissions")
            rels = [e.rel for e in pc.iter_entries(r)]
            self.assertIn("CLAUDE.md", rels)
            self.assertNotIn("locked/a.md", rels)
        finally:
            os.chmod(os.path.join(r, "locked"), 0o700)


class FingerprintTests(TmpCase):
    def setUp(self):
        super().setUp()
        put(self.root, "CLAUDE.md", "# rules\n- `notes/`\n")
        put(self.root, "notes/a b.md", "x")
        put(self.root, "数据/raw.csv", "1,2\n")
        self.fp = pc.fingerprint(self.root)

    def test_shape_and_stability(self):
        self.assertRegex(self.fp, r"^[0-9a-f]{40}$")
        self.assertEqual(pc.fingerprint(self.root), self.fp)
        self.assertEqual(pc.fingerprint(Path(self.root)), self.fp)

    def test_own_state_and_os_junk_do_not_change_it(self):
        pc.ensure_state(self.root)
        pc.atomic_write_json(self.state("state.json"), {"fingerprint": self.fp})
        put(self.root, ".claude/project-architect/reports/last-report.md", "No change since last run\n")
        self.assertTrue(pc.acquire_lock(self.root))
        fp2 = pc.fingerprint(self.root)
        pc.release_lock(self.root)
        put(self.root, ".DS_Store", "junk")
        put(self.root, "notes/.DS_Store", "junk")
        put(self.root, ".git/index", "x")
        # creating .claude/ itself is a real change of the tree (a new directory) ...
        self.assertNotEqual(fp2, self.fp)
        # ... but nothing after that is
        self.assertEqual(pc.fingerprint(self.root), fp2)
        put(self.root, ".claude/project-architect/journal/20260102-030405.jsonl", "{}\n")
        self.assertEqual(pc.fingerprint(self.root), fp2)

    def test_changes_that_must_be_seen(self):
        seen = {self.fp}

        def changed(what):
            fp = pc.fingerprint(self.root)
            self.assertNotIn(fp, seen, what)
            seen.add(fp)

        put(self.root, "notes/new.md", "x")
        changed("new file")
        os.makedirs(os.path.join(self.root, "empty dir"))
        changed("new empty directory")
        os.rename(os.path.join(self.root, "notes", "new.md"), os.path.join(self.root, "notes", "renamed.md"))
        changed("rename")
        put(self.root, "数据/raw.csv", "1,2,3\n")
        changed("size change")
        p = os.path.join(self.root, "notes", "a b.md")
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000000))
        changed("mtime change")
        os.symlink("CLAUDE.md", os.path.join(self.root, "AGENTS.md"))
        changed("new symlink")
        os.remove(os.path.join(self.root, "notes", "renamed.md"))
        changed("removal")

    def test_symlink_retarget_is_seen(self):
        link = os.path.join(self.root, "current")
        os.symlink("notes", link)
        fp1 = pc.fingerprint(self.root)
        st = os.lstat(link)
        os.remove(link)
        os.symlink("数据", link)
        os.utime(link, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)
        self.assertNotEqual(pc.fingerprint(self.root), fp1)

    def test_rule_content_change_with_same_size_and_mtime_is_seen(self):
        p = os.path.join(self.root, "CLAUDE.md")
        st = os.stat(p)
        put(self.root, "CLAUDE.md", "# rules\n- `nodes/`\n")
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(os.stat(p).st_size, st.st_size)
        self.assertNotEqual(pc.fingerprint(self.root), self.fp)

    def test_nested_repository_contents_are_left_out(self):
        put(self.root, "vendor/up/.git/HEAD", "x")
        put(self.root, "vendor/up/a.c", "x")
        fp1 = pc.fingerprint(self.root)
        self.assertNotEqual(fp1, self.fp)
        put(self.root, "vendor/up/a.c", "changed upstream")
        put(self.root, "vendor/up/new.c", "x")
        self.assertEqual(pc.fingerprint(self.root), fp1)

    def test_credential_files_are_not_opened(self):
        put(self.root, ".env", "API_KEY=x")
        put(self.root, ".codex/config.toml", "key = 'x'")
        os.chmod(os.path.join(self.root, ".env"), 0)
        os.chmod(os.path.join(self.root, ".codex", "config.toml"), 0)
        fp1 = pc.fingerprint(self.root)       # would raise if it tried to read them
        self.assertNotEqual(fp1, self.fp)     # their presence is still a change

    def test_record_length_settings_are_part_of_it(self):
        """status_dated_lines and record_max_lines decide what the scan
        reports, so changing one must end the daily run's "no change" shortcut
        although config.json lies in the state directory."""
        path = ".claude/project-architect/config.json"
        put(self.root, path, json.dumps({"planner_timeout": 600}))
        base = pc.fingerprint(self.root)
        # the two limits written out at their default values change nothing
        put(self.root, path, json.dumps({"planner_timeout": 600, "status_dated_lines": 8,
                                         "record_max_lines": 300}))
        self.assertEqual(pc.fingerprint(self.root), base)
        seen = {base}
        for doc in ({"status_dated_lines": 5}, {"status_dated_lines": 5, "record_max_lines": 120},
                    {"status_dated_lines": 6, "record_max_lines": 120}, {"record_max_lines": 119}):
            put(self.root, path, json.dumps(dict(doc, planner_timeout=600)))
            fp = pc.fingerprint(self.root)
            self.assertNotIn(fp, seen, doc)
            seen.add(fp)
            self.assertEqual(pc.fingerprint(self.root), fp)
        put(self.root, path, json.dumps({"planner_timeout": 600}))     # back to the start
        self.assertEqual(pc.fingerprint(self.root), base)
        # the same with the config handed in, and without it
        self.assertEqual(pc.fingerprint(self.root, pc.load_config(self.root)), base)
        partial = {"planner_timeout": 600}
        self.assertEqual(pc.fingerprint(self.root, partial), base)
        partial["record_max_lines"] = 100
        self.assertNotEqual(pc.fingerprint(self.root, partial), base)


# ----------------------------------------------------------------- markers

ENTRY_EXAMPLE = """# Project name

One sentence: what this folder is for.

<!-- pa:tree -->
## Map
- `deliverables/` — final versions handed to others
- `sources/raw/` — material as received, never edited
- `archive/` — superseded, kept
- `STATUS.md` — where things stand now

## Now
@STATUS.md

<!-- pa:landing -->
## Where new things go
| What | Pattern | Where |
|---|---|---|
| final documents | `*.pdf`, `*.docx` | `deliverables/` |
| anything unsorted | `*` | `inbox/` |

<!-- pa:memory -->
## Memory
| Kind | File | Written when |
|---|---|---|
| status | `STATUS.md` | a stage of work ends |
| decisions | `DECISIONS.md` | the user settles something |
| inbox | `inbox/` | anything without a home; cleared by the daily run |

## Where to look
- before changing something already decided → `DECISIONS.md`

<!-- pa:protected -->
## Red lines
- never delete; superseded items move to `archive/`
- `sources/raw/` is never edited
"""


class MarkerTests(unittest.TestCase):
    def one(self, text, marker=None):
        blocks = pc.parse_markers(text)
        if marker:
            blocks = [b for b in blocks if b["marker"] == marker]
        self.assertEqual(len(blocks), 1, blocks)
        return blocks[0]

    def test_documented_entry_file_shape(self):
        blocks = pc.parse_markers(ENTRY_EXAMPLE)
        self.assertEqual([b["marker"] for b in blocks],
                         ["pa:tree", "pa:landing", "pa:memory", "pa:protected"])
        self.assertEqual([b["kind"] for b in blocks], ["list", "table", "table", "list"])
        tree, landing, memory, protected = blocks
        self.assertEqual(tree["marker_line"], 5)
        self.assertEqual((tree["start_line"], tree["end_line"]), (7, 10))
        self.assertEqual([i["lead"] for i in tree["items"]],
                         [["deliverables/"], ["sources/raw/"], ["archive/"], ["STATUS.md"]])
        self.assertEqual(tree["items"][0]["text"], "final versions handed to others")
        self.assertEqual(tree["lines"], [7, 8, 9, 10])
        self.assertEqual(tree["items"][3]["line"], 10)
        self.assertEqual(landing["header"], ["What", "Pattern", "Where"])
        self.assertEqual(landing["items"], [["final documents", "`*.pdf`, `*.docx`", "`deliverables/`"],
                                            ["anything unsorted", "`*`", "`inbox/`"]])
        self.assertEqual(landing["lines"], [19, 20])
        self.assertEqual((landing["start_line"], landing["end_line"]), (17, 20))
        self.assertEqual(pc.backticked(landing["items"][0][1]), ["*.pdf", "*.docx"])
        self.assertEqual([r[0] for r in memory["items"]], ["status", "decisions", "inbox"])
        self.assertEqual(pc.backticked(memory["items"][1][1]), ["DECISIONS.md"])
        # the "where to look" list after the memory table belongs to no marker
        self.assertEqual(memory["end_line"], 28)
        # a token inside a sentence is a token, but it does not lead the item
        self.assertEqual(protected["items"][0]["tokens"], ["archive/"])
        self.assertEqual(protected["items"][0]["lead"], [])
        self.assertEqual(protected["items"][0]["text"],
                         "never delete; superseded items move to `archive/`")
        self.assertEqual(protected["items"][1]["lead"], ["sources/raw/"])
        self.assertEqual(protected["items"][1]["text"], "is never edited")

    def test_marker_blocks_helper(self):
        self.assertEqual(len(pc.marker_blocks(ENTRY_EXAMPLE, "tree")), 1)
        self.assertEqual(len(pc.marker_blocks(ENTRY_EXAMPLE, "pa:landing")), 1)
        self.assertEqual(pc.marker_blocks(ENTRY_EXAMPLE, "authority"), [])

    def test_no_heading_and_blank_lines_between(self):
        b = self.one("<!-- pa:archive -->\n\n\n- `archive/`\n- `_归档_/旧 版本/`\n")
        self.assertEqual(b["kind"], "list")
        self.assertEqual([i["lead"] for i in b["items"]], [["archive/"], ["_归档_/旧 版本/"]])
        self.assertEqual((b["marker_line"], b["start_line"], b["end_line"]), (1, 4, 5))

    def test_at_most_one_heading_is_skipped(self):
        b = self.one("<!-- pa:discard -->\n## A\n\n### B\n- `build/`\n")
        self.assertEqual(b["kind"], "empty")
        self.assertEqual(b["items"], [])
        self.assertEqual((b["start_line"], b["end_line"]), (1, 1))

    def test_paragraph_in_between_means_no_block(self):
        b = self.one("<!-- pa:discard -->\n## Caches\nThese may go:\n- `build/`\n")
        self.assertEqual(b["kind"], "empty")

    def test_marker_at_end_of_file_and_stacked_markers(self):
        self.assertEqual(self.one("text\n<!-- pa:authority -->")["kind"], "empty")
        blocks = pc.parse_markers("<!-- pa:authority -->\n<!-- pa:protected -->\n- `a/`\n")
        self.assertEqual([(b["marker"], b["kind"]) for b in blocks],
                         [("pa:authority", "empty"), ("pa:protected", "list")])

    def test_empty_authority_differs_from_absent(self):
        self.assertEqual(pc.marker_blocks("# x\n- `move-files`\n", "authority"), [])
        got = pc.marker_blocks("<!-- pa:authority -->\n## May do\n\n## Next\n", "authority")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["items"], [])

    def test_marker_must_stand_alone_on_its_line(self):
        text = ("The line `<!-- pa:tree -->` marks the map.\n"
                "Write <!-- pa:tree --> before the list.\n"
                "- `a/`\n\n"
                "<!-- pa:tree -->\n- `real/` — the real one\n")
        b = self.one(text)
        self.assertEqual(b["marker_line"], 5)
        self.assertEqual(b["items"][0]["lead"], ["real/"])

    def test_marker_inside_a_code_fence_is_ignored(self):
        text = ("```markdown\n<!-- pa:tree -->\n## Map\n- `fake/`\n```\n\n"
                "~~~\n<!-- pa:protected -->\n- `also-fake/`\n~~~\n")
        self.assertEqual(pc.parse_markers(text), [])

    def test_marker_spelling(self):
        for line in ["<!--pa:tree-->", "  <!--   pa:tree   -->  ", "<!-- PA:TREE -->".lower()]:
            self.assertEqual(self.one(line + "\n- `a/`\n")["marker"], "pa:tree")
        self.assertEqual(self.one("<!-- pa:redlines -->\n- x\n")["marker"], "pa:redlines")
        self.assertEqual(pc.parse_markers("<!-- skills-evolve:begin -->\n- x\n<!-- pa -->\n- y\n"), [])

    def test_list_item_parsing(self):
        text = "\n".join([
            "<!-- pa:tree -->",
            "- `a/` — first",
            "* `b c/d e.md`: with spaces",
            "+ **`bold/`** – emphasised",
            "1. `one.md` numbered",
            "2) `two.md`",
            "- [`linked/`](linked/) — link-wrapped",
            "- `x/`, `y/` and `z/` together",
            "- [ ] `todo.md` checkbox",
            "- no token here",
            "- ``double `tick` span`` desc",
            "",
        ])
        items = self.one(text)["items"]
        self.assertEqual([i["lead"] for i in items], [
            ["a/"], ["b c/d e.md"], ["bold/"], ["one.md"], ["two.md"], ["linked/"],
            ["x/", "y/"], ["todo.md"], [], ["double `tick` span"]])
        self.assertEqual([i["text"] for i in items], [
            "first", "with spaces", "emphasised", "numbered", "", "link-wrapped",
            "and `z/` together", "checkbox", "no token here", "desc"])
        self.assertEqual(items[6]["tokens"], ["x/", "y/", "z/"])
        self.assertEqual([i["line"] for i in items], list(range(2, 12)))

    def test_nested_items_and_continuation_lines(self):
        text = "\n".join([
            "<!-- pa:tree -->",
            "- `src/` — code",
            "  continued description with `extra/token`",
            "  - `src/lib/` — nested",
            "\t- `src/bin/` — nested with a tab",
            "- `docs/` — docs",
            "",
        ])
        b = self.one(text)
        items = b["items"]
        self.assertEqual([i["lead"] for i in items], [["src/"], ["src/lib/"], ["src/bin/"], ["docs/"]])
        self.assertEqual([i["indent"] for i in items], [0, 2, 4, 0])
        self.assertEqual(items[0]["tokens"], ["src/", "extra/token"])
        self.assertIn("continued description", items[0]["text"])
        self.assertEqual(b["lines"], [2, 4, 5, 6])
        self.assertEqual(b["end_line"], 6)

    def test_loose_list_and_where_a_list_ends(self):
        text = "\n".join([
            "<!-- pa:protected -->",
            "- `a/`",
            "",
            "- `b/`",
            "",
            "    indented continuation of b",
            "",
            "A paragraph ends the list.",
            "- `not-protected/`",
        ])
        b = self.one(text)
        self.assertEqual([i["lead"] for i in b["items"]], [["a/"], ["b/"]])
        self.assertEqual(b["end_line"], 6)

    def test_list_ends_at_paragraph_without_blank_line(self):
        b = self.one("<!-- pa:discard -->\n- `build/`\nAlso consider `src/` carefully.\n- `src/`\n")
        self.assertEqual([i["lead"] for i in b["items"]], [["build/"]])

    def test_list_ends_at_heading_marker_table_and_fence(self):
        for stop in ["## Next", "<!-- pa:tree -->", "| a | b |", "```"]:
            b = pc.parse_markers("<!-- pa:discard -->\n- `build/`\n%s\n- `src/`\n" % stop)[0]
            self.assertEqual([i["lead"] for i in b["items"]], [["build/"]], stop)

    def test_fenced_block_inside_an_item_is_skipped(self):
        text = "<!-- pa:tree -->\n- `a/` — see:\n  ```\n  - `inside/code`\n  ```\n- `b/`\n"
        b = self.one(text)
        self.assertEqual([i["lead"] for i in b["items"]], [["a/"], ["b/"]])

    def test_table_details(self):
        text = "\n".join([
            "<!-- pa:landing -->",
            "| What | Pattern | Where |",
            "|:-----|:-------:|------:|",
            "| logs | `*.log` | `logs/` |",
            "| piped | `a\\|b.txt` | `x/` |",
            "| in code | `{a|b}.md` | `y/` |",
            "| 中文 strict | `*.草稿.md` | `草稿 箱/` |",
            "|  | `empty-first` | `z/` |",
            "no leading pipe | `*.x` | `w/`",
            "",
            "| another | table | here |",
        ])
        b = self.one(text)
        self.assertEqual(b["kind"], "table")
        self.assertEqual(b["header"], ["What", "Pattern", "Where"])
        self.assertEqual(b["items"], [
            ["logs", "`*.log`", "`logs/`"],
            ["piped", "`a|b.txt`", "`x/`"],
            ["in code", "`{a|b}.md`", "`y/`"],
            ["中文 strict", "`*.草稿.md`", "`草稿 箱/`"],
            ["", "`empty-first`", "`z/`"],
            ["no leading pipe", "`*.x`", "`w/`"],
        ])
        self.assertEqual(b["lines"], [4, 5, 6, 7, 8, 9])
        self.assertEqual((b["start_line"], b["end_line"]), (2, 9))

    def test_table_without_separator_keeps_every_row(self):
        b = self.one("<!-- pa:memory -->\n| status | `STATUS.md` | when |\n| log | `LOG.md` | daily |\n")
        self.assertIsNone(b["header"])
        self.assertEqual(len(b["items"]), 2)

    def test_table_without_outer_pipes(self):
        b = self.one("<!-- pa:memory -->\nKind | File | When\n--- | --- | ---\nstatus | `S.md` | x\n")
        self.assertEqual(b["kind"], "table")
        self.assertEqual(b["items"], [["status", "`S.md`", "x"]])

    def test_code_block(self):
        text = "<!-- pa:tree -->\n## Map\n\n```text\nproj/\n├── a/\n└── b.md\n```\nafter\n"
        b = self.one(text)
        self.assertEqual(b["kind"], "code")
        self.assertEqual(b["info"], "text")
        self.assertEqual(b["items"], ["proj/", "├── a/", "└── b.md"])
        self.assertEqual(b["lines"], [5, 6, 7])
        self.assertEqual((b["start_line"], b["end_line"]), (4, 8))

    def test_unclosed_code_block_runs_to_the_end(self):
        b = self.one("<!-- pa:tree -->\n```\na/\nb/")
        self.assertEqual(b["items"], ["a/", "b/"])
        self.assertEqual(b["end_line"], 4)

    def test_crlf_text_gives_the_same_blocks(self):
        lf = pc.parse_markers(ENTRY_EXAMPLE)
        crlf = pc.parse_markers(ENTRY_EXAMPLE.replace("\n", "\r\n"))
        self.assertEqual(lf, crlf)

    def test_line_numbers_ignore_form_feeds(self):
        b = self.one("a\x0cb\n\u2028c\n<!-- pa:tree -->\n- `x/`\n")
        self.assertEqual(b["marker_line"], 3)

    def test_backticked(self):
        self.assertEqual(pc.backticked("see `a/b.md` and ``c `d` e`` but not ` `"), ["a/b.md", "c `d` e"])
        self.assertEqual(pc.backticked("none here"), [])
        self.assertEqual(pc.backticked("`  padded  `"), ["padded"])

    def test_units_shared_and_check_blocks(self):
        text = "\n".join([
            "# P",
            "<!-- pa:units -->",
            "## Units",
            "| Unit | Folder | Status file |",
            "|---|---|---|",
            "| `sb` | `projects/sb/` | `projects/sb/STATUS.md` |",
            "| `res` | `projects/res/` | `projects/res/STATUS.md` |",
            "",
            "<!-- pa:shared -->",
            "- `deliverables/` — finished outputs of all units",
            "- never rename; items in `sources/raw/` are read-only",
            "",
            "<!-- pa:check -->",
            "## Check your work",
            "- `python3 tools/check.py --all` — must pass after any change",
            "- every figure can be rebuilt from a script",
            "",
        ])
        blocks = pc.parse_markers(text)
        self.assertEqual([(b["marker"], b["kind"]) for b in blocks],
                         [("pa:units", "table"), ("pa:shared", "list"), ("pa:check", "list")])
        units, shared, check = blocks
        self.assertEqual(units["header"], ["Unit", "Folder", "Status file"])
        self.assertEqual(units["items"], [
            ["`sb`", "`projects/sb/`", "`projects/sb/STATUS.md`"],
            ["`res`", "`projects/res/`", "`projects/res/STATUS.md`"]])
        self.assertEqual(units["lines"], [6, 7])
        self.assertEqual((units["marker_line"], units["start_line"], units["end_line"]), (2, 4, 7))
        # a directory the list governs is the token that opens the item
        self.assertEqual([i["lead"] for i in shared["items"]], [["deliverables/"], []])
        self.assertEqual(shared["items"][0]["text"], "finished outputs of all units")
        self.assertEqual(shared["lines"], [10, 11])
        self.assertEqual([i["lead"] for i in check["items"]],
                         [["python3 tools/check.py --all"], []])
        self.assertEqual(check["items"][0]["text"], "must pass after any change")
        self.assertEqual(check["lines"], [15, 16])
        self.assertEqual([len(pc.marker_blocks(text, n)) for n in ("units", "shared", "check")],
                         [1, 1, 1])
        self.assertEqual(pc.marker_blocks(text, "units")[0]["kind"], "table")

    def test_unit_rows(self):
        text = "\n".join([
            "<!-- pa:units -->",
            "| Unit | Folder | Status file |",
            "|---|---|---|",
            "| `sb` | `projects/sb/` | `projects/sb/STATUS.md` |",
            "| res | `projects/res/` | `../shared/STATUS-res.md` |",
            "| **big** | `big/` and its data | `big/STATUS.md` |",
            "| `short` | `short/` |",
            "",
        ])
        self.assertEqual(pc.unit_rows(text), [
            {"unit": "sb", "folder": "projects/sb/", "status": "projects/sb/STATUS.md", "line": 4},
            {"unit": "res", "folder": "projects/res/", "status": "../shared/STATUS-res.md", "line": 5},
            {"unit": "big", "folder": "big/", "status": "big/STATUS.md", "line": 6},
        ])
        self.assertEqual(pc.unit_rows("| unit | folder | status file |\n| sb | a/ | a/S.md |\n"), [])
        self.assertEqual(pc.unit_rows("<!-- pa:units -->\n- `sb`\n"), [])
        self.assertEqual(pc.unit_rows(""), [])

    def test_marker_kinds_of_the_new_blocks(self):
        # what each marker must be followed by, as the scanner reads it
        self.assertEqual(self.one("<!-- pa:units -->\n| u | f | s |\n|---|---|---|\n| a | b | c |\n")["kind"],
                         "table")
        self.assertEqual(self.one("<!-- pa:units -->\n- `a`\n")["kind"], "list")
        self.assertEqual(self.one("<!-- pa:shared -->\n- `a/`\n")["kind"], "list")
        self.assertEqual(self.one("<!-- pa:check -->\n- `make test`\n")["kind"], "list")
        self.assertEqual(self.one("<!-- pa:check -->")["kind"], "empty")
        self.assertEqual(self.one("<!-- pa:check -->\n```\nmake test\n```\n")["kind"], "code")


# --------------------------------------------------------------- path tokens

class TokenTests(unittest.TestCase):
    def toks(self, text, kind=None):
        return [t for t, _, k in pc.path_tokens(text) if kind is None or k == kind]

    def test_backticked_paths(self):
        text = ("See `docs/guide.md`, `notes/`, `STATUS.md`, `data/raw`, `.gitignore`, "
                "`./run.sh`, `../Thesis/Figs/`, `Makefile`, `.claude/rules/style.md`, "
                "`决策记录.md`, `记录/记录.md`, `MATLAB/plots`, `a/b/c.tar.gz`.")
        self.assertEqual(self.toks(text), [
            "docs/guide.md", "notes/", "STATUS.md", "data/raw", ".gitignore", "./run.sh",
            "../Thesis/Figs/", "Makefile", ".claude/rules/style.md", "决策记录.md",
            "记录/记录.md", "MATLAB/plots", "a/b/c.tar.gz"])
        self.assertEqual(set(k for _, _, k in pc.path_tokens(text)), {"backtick"})

    def test_things_that_are_not_paths(self):
        for span in [
            "https://example.com/notes/a.md", "http://x.io", "ftp://h/f.txt", "mailto:a@b.com",
            "www.example.com/a.md", "example.com/docs/a.md", "github.com/user/repo",
            "/usr/local/bin/tool", "/glm", "~/notes/a.md", "~", "C:\\Users\\x\\a.md",
            "*.pdf", "docs/*.md", "**/STATUS.md", "report_??.pdf", "data/[0-9]/x",
            "plans/<run>.json", "<project>/x.md", "Projects/<分组>/Thesis/", "{name}.md",
            "docs/[name].md", "$HOME/x.md", "${ROOT}/a.md", "%APPDATA%/x",
            ".pdf", ".md", ".slxc", ".m", "payload.parts", "os.path.join", "obj.method()",
            "config.planner_cmd", "v1.2.3", "3.14", "e.g.", "status", "move-files",
            "pa:tree", "session:ab12", "key=value", "a, b", "--root", "-rf", "@types/node",
            "@STATUS.md", "and/or", "I/O", "n/a", "1/2", "24/7", "2026/01/02", "TCP/IP",
            "YYYYMMDD-HHMMSS.md", "text/pNNN.txt", "a//b", "...", "docs/....md", ".", "..", "./",
            "status older than content", "what | pattern | where", "No change since last run",
            "x = load('data/raw.mat')", "fnmatch('a.md', '*.md')", ".git/", "node_modules/",
            ".git/config", "src/__pycache__/", ".DS_Store", "", "  ",
        ]:
            self.assertEqual(self.toks("before `%s` after" % span), [], span)

    def test_file_with_line_suffix(self):
        self.assertEqual(self.toks("at `scripts/apply.py:97` and `sm.py:138-151` and `a/b.md:3:14`"),
                         ["scripts/apply.py", "sm.py", "a/b.md"])

    def test_spans_with_spaces(self):
        self.assertEqual(self.toks("`draft v2.md` and `My Notes/2026 plan.md` and `草稿 箱/`"),
                         ["draft v2.md", "My Notes/2026 plan.md", "草稿 箱/"])
        self.assertEqual(self.toks("`read and/or write`, `two words`, `data/raw or data/clean`"), [])

    def test_commands_yield_their_path_arguments(self):
        cases = [
            ("python3 .claude/scripts/check_workspace.py", [".claude/scripts/check_workspace.py"]),
            ("python3 scripts/pa_scan.py --root <project> --json <tmp>/scan.json", ["scripts/pa_scan.py"]),
            ("cp -r .claude/templates/project-skeleton Projects/<a>/<b>", [".claude/templates/project-skeleton"]),
            ("cp notes/a.md archive/a.md", ["notes/a.md", "archive/a.md"]),
            ("git checkout feature/login", []),
            ("git add notes.md", ["notes.md"]),
            ("npm install @types/node", []),
            ("npm run build", []),
            ("./tools/run.sh --fast", ["./tools/run.sh"]),
            ("cd notes/ && ls", ["notes/"]),
            ("cat docs/a.md | grep x > out/b.txt", ["docs/a.md", "out/b.txt"]),
            ("docker run org/image", []),
            ("git add .", []),
            ("make -C build/ all", ["build/"]),
        ]
        for span, want in cases:
            self.assertEqual(self.toks("run `%s` now" % span), want, span)

    def test_markdown_links(self):
        text = "\n".join([
            "[guide](docs/guide.md) and ![fig](img/fig 1.png) and [t](a.md \"Title\")",
            "[enc](my%20file.md) [cjk](%E7%AC%94%E8%AE%B0/%E8%AE%B0%E5%BD%95.md)",
            "[angle](<docs/my file.md>) [frag](docs/a.md#section) [q](b.md?raw=1)",
            "[paren](docs/file(1).md) [up](../sibling/x.md) [dir](notes/)",
            "[`code text`](real/target.md)",
        ])
        self.assertEqual(self.toks(text, "link"), [
            "docs/guide.md", "img/fig 1.png", "a.md", "my file.md", "笔记/记录.md",
            "docs/my file.md", "docs/a.md", "b.md", "docs/file(1).md", "../sibling/x.md",
            "notes/", "real/target.md"])

    def test_links_that_are_not_project_paths(self):
        text = "\n".join([
            "[a](https://example.com/notes/a.md) [b](http://x.y/z.md) [c](mailto:me@x.org)",
            "[d](#anchor) [e](/abs/path.md) [f](~/x.md) [g](无) [h](docs/<name>.md)",
            "[i](obsidian://open?vault=x) [j]() [k](*.md) [[wiki link]] [l](file:///tmp/x.png)",
        ])
        self.assertEqual(self.toks(text), [])

    def test_link_inside_code_is_not_a_link(self):
        self.assertEqual(self.toks("write `[text](target.md)` to link"), [])

    def test_reference_definitions_and_html(self):
        text = "\n".join([
            "[ref]: docs/ref.md \"title\"",
            "[web]: https://example.com/x.md",
            "[^1]: a footnote about notes.md",
            "<img src=\"img/a b.png\" alt=x> <a href='docs/x.md#top'>x</a> <a href=\"https://e.com/a.md\">e</a>",
        ])
        self.assertEqual(self.toks(text, "link"), ["docs/ref.md", "img/a b.png", "docs/x.md"])

    def test_imports(self):
        text = "\n".join([
            "@STATUS.md",
            "See @docs/rules.md and @./local/notes.md, then @决策记录.md。",
            "- @.claude/extra/style.md.",
            "Not imports: me@example.com, @alice, @README, @~/.claude/x.md, @/abs/x.md, @john.doe",
            "Not in code: `@inline/code.md`",
            "@docs/<name>.md and @docs/*.md",
        ])
        got = [(t, n) for t, n, k in pc.path_tokens(text) if k == "import"]
        self.assertEqual(got, [("STATUS.md", 1), ("docs/rules.md", 2), ("./local/notes.md", 2),
                               ("决策记录.md", 2), (".claude/extra/style.md", 3)])
        self.assertEqual(self.toks(text, "backtick"), [])

    def test_fenced_code_is_excluded(self):
        text = "\n".join([
            "`before.md`",
            "```bash",
            "cat `inside/code.md` and [x](inside/link.md)",
            "@inside/import.md",
            "```",
            "~~~",
            "`tilde/fence.md`",
            "~~~",
            "`after.md`",
        ])
        self.assertEqual(pc.path_tokens(text), [("before.md", 1, "backtick"), ("after.md", 9, "backtick")])

    def test_html_comments_are_excluded(self):
        text = "\n".join([
            "`a.md` <!-- old: `gone/b.md` [x](gone/c.md) --> `d.md`",
            "<!--",
            "`hidden/e.md`",
            "--> `f.md`",
            "<!-- pa:tree -->",
            "- `g/`",
        ])
        self.assertEqual(self.toks(text), ["a.md", "d.md", "f.md", "g/"])

    def test_line_numbers_and_order(self):
        text = "x\n\n[b](b.md) then `a.md` then @c.md\n\n`d/`\n"
        self.assertEqual(pc.path_tokens(text), [
            ("b.md", 3, "link"), ("a.md", 3, "backtick"), ("c.md", 3, "import"), ("d/", 5, "backtick")])

    def test_crlf_text(self):
        text = "`a.md`\r\n\r\n[b](b.md)\r\n"
        self.assertEqual(pc.path_tokens(text), [("a.md", 1, "backtick"), ("b.md", 3, "link")])

    def test_tree_in_code_block_needs_the_marker(self):
        tree = "\n".join([
            "```",
            "project/",
            "├── CLAUDE.md                 ← entry",
            "├── .claude/",
            "│   ├── references/",
            "│   │   └── protocols.md      ← conventions",
            "│   └── templates/",
            "│       └── <name>.md         ← placeholder line",
            "└── Projects/",
            "    ├── _index.md             # index",
            "    └── <group>/",
            "        └── Thesis/",
            "```",
        ])
        self.assertEqual(self.toks("## Map\n" + tree), [])
        got = pc.path_tokens("<!-- pa:tree -->\n## Map\n" + tree)
        self.assertEqual(got, [
            ("CLAUDE.md", 5, "tree"),
            (".claude/", 6, "tree"),
            (".claude/references/", 7, "tree"),
            (".claude/references/protocols.md", 8, "tree"),
            (".claude/templates/", 9, "tree"),
            ("Projects/", 11, "tree"),
            ("Projects/_index.md", 12, "tree"),
        ])

    def test_pa_tree_list_items_are_backtick_tokens(self):
        got = pc.path_tokens("<!-- pa:tree -->\n- `src/` — code, see `docs/arch.md`\n- `README.md`\n")
        self.assertEqual(got, [("src/", 2, "backtick"), ("docs/arch.md", 2, "backtick"),
                               ("README.md", 3, "backtick")])

    def test_other_marker_code_blocks_stay_excluded(self):
        self.assertEqual(self.toks("<!-- pa:protected -->\n```\na/\nb.md\n```\n"), [])

    def test_real_world_rule_lines(self):
        text = "\n".join([
            "| 命名公约 | `.claude/references/protocols.md` §5 |",
            "| 新建 .m 文件 | 从 `project-skeleton/MATLAB/_template.m`(或 `Python/_template.py`)起手 |",
            "- 🗑️ 可删(`.slxc` / `slprj/` / `__pycache__/` / `.DS_Store` 等自动缓存)",
            "- 归档进 `_backup_*` / `_deprecated_*` / `_legacy/`",
            "- 先 `cp` 到 `/tmp/name.png`,正文给 `file:///tmp/name.png`",
            "- 工作区 `.mcp.json` 已注册(`infra/matlab/v1-tools/tools.json` 的 6 工具,working-folder→`Projects/`)",
        ])
        self.assertEqual(self.toks(text), [
            ".claude/references/protocols.md", "project-skeleton/MATLAB/_template.m",
            "Python/_template.py", "slprj/", "_legacy/", ".mcp.json",
            "infra/matlab/v1-tools/tools.json", "Projects/"])


class TreeTests(unittest.TestCase):
    def paths(self, text):
        return [(e["path"], e["is_dir"]) for e in pc.parse_tree(text.split("\n")) if not e["placeholder"]]

    def test_box_drawing_with_root_label(self):
        text = ("工作区/\n"
                "├── CLAUDE.md                ← 本文件\n"
                "├── .claude/\n"
                "│   ├── scripts/\n"
                "│   │   └── check.py         ← 校验\n"
                "│   └── skills/              ← 本地 skill\n"
                "│       ├── 写作 套件          ← 一组\n"
                "│       └── tool-a           ← 入口(matplotlib·IEEE)\n"
                "└── Projects/\n"
                "    └── _index.md\n")
        self.assertEqual(self.paths(text), [
            ("CLAUDE.md", False), (".claude", True), (".claude/scripts", True),
            (".claude/scripts/check.py", False), (".claude/skills", True),
            (".claude/skills/写作 套件", False), (".claude/skills/tool-a", False),
            ("Projects", True), ("Projects/_index.md", False)])

    def test_ascii_connectors(self):
        text = (".\n"
                "|-- src/\n"
                "|   |-- main.py   # entry point\n"
                "|   `-- lib/\n"
                "|       +-- util.py\n"
                "`-- README.md\n")
        self.assertEqual(self.paths(text), [("src", True), ("src/main.py", False), ("src/lib", True),
                                            ("src/lib/util.py", False), ("README.md", False)])

    def test_plain_indentation_without_root_label(self):
        text = ("docs/\n"
                "  guide.md      user guide\n"
                "  img/\n"
                "    fig 1.png\n"
                "src/\n"
                "\tmain.c\n"
                "README.md - start here\n")
        self.assertEqual(self.paths(text), [("docs", True), ("docs/guide.md", False), ("docs/img", True),
                                            ("docs/img/fig 1.png", False), ("src", True),
                                            ("src/main.c", False), ("README.md", False)])

    def test_placeholders_and_notes(self):
        text = ("proj/\n"
                "├── <group>/\n"
                "│   └── Thesis/\n"
                "├── data/ (raw inputs)\n"
                "├── report (1).pdf\n"
                "├── link.md -> real.md\n"
                "├── ...\n"
                "└── out/*.log\n")
        ents = pc.parse_tree(text.split("\n"))
        self.assertEqual([(e["path"], e["placeholder"]) for e in ents], [
            ("<group>", True), ("<group>/Thesis", True), ("data", False),
            ("report (1).pdf", False), ("link.md", False), ("out/*.log", True)])
        self.assertEqual([e["index"] for e in ents], [1, 2, 3, 4, 5, 7])

    def test_empty_and_blank(self):
        self.assertEqual(pc.parse_tree([]), [])
        self.assertEqual(pc.parse_tree(["", "   ", "│"]), [])
        self.assertEqual(self.paths("only.md"), [("only.md", False)])


# --------------------------------------------------------------- rule files

class EntryFileTests(TmpCase):
    def test_none(self):
        self.assertIsNone(pc.resolve_entry_file(self.root))
        self.assertEqual(pc.find_rule_files(self.root), [])

    def test_claude_only(self):
        put(self.root, "CLAUDE.md", "x")
        self.assertEqual(pc.resolve_entry_file(self.root), ("CLAUDE.md", []))

    def test_agents_links_to_claude(self):
        put(self.root, "CLAUDE.md", "x")
        os.symlink("CLAUDE.md", os.path.join(self.root, "AGENTS.md"))
        self.assertEqual(pc.resolve_entry_file(self.root), ("CLAUDE.md", ["AGENTS.md"]))
        self.assertEqual(pc.find_rule_files(self.root), ["CLAUDE.md"])

    def test_claude_links_to_agents(self):
        put(self.root, "AGENTS.md", "x")
        os.symlink("AGENTS.md", os.path.join(self.root, "CLAUDE.md"))
        self.assertEqual(pc.resolve_entry_file(self.root), ("AGENTS.md", ["CLAUDE.md"]))
        self.assertEqual(pc.find_rule_files(self.root), ["AGENTS.md"])

    def test_absolute_link_target(self):
        put(self.root, "AGENTS.md", "x")
        os.symlink(os.path.join(self.root, "AGENTS.md"), os.path.join(self.root, "CLAUDE.md"))
        self.assertEqual(pc.resolve_entry_file(self.root), ("AGENTS.md", ["CLAUDE.md"]))

    def test_agents_only(self):
        put(self.root, "AGENTS.md", "x")
        real, aliases = pc.resolve_entry_file(self.root)
        self.assertEqual((real, aliases), ("AGENTS.md", []))
        self.assertNotIn("CLAUDE.md", [real] + aliases)

    def test_two_separate_files(self):
        put(self.root, "CLAUDE.md", "claude rules")
        put(self.root, "AGENTS.md", "other agents")
        self.assertEqual(pc.resolve_entry_file(self.root), ("CLAUDE.md", []))

    def test_hard_linked_pair(self):
        a = put(self.root, "CLAUDE.md", "x")
        os.link(a, os.path.join(self.root, "AGENTS.md"))
        self.assertEqual(pc.resolve_entry_file(self.root), ("CLAUDE.md", ["AGENTS.md"]))

    def test_link_to_a_file_elsewhere_in_the_project(self):
        put(self.root, "docs/规则 rules.md", "x")
        os.symlink("docs/规则 rules.md", os.path.join(self.root, "CLAUDE.md"))
        os.symlink("CLAUDE.md", os.path.join(self.root, "AGENTS.md"))       # chain
        self.assertEqual(pc.resolve_entry_file(self.root),
                         ("docs/规则 rules.md", ["CLAUDE.md", "AGENTS.md"]))

    def test_dangling_link_falls_through(self):
        os.symlink("AGENTS.md", os.path.join(self.root, "CLAUDE.md"))
        self.assertIsNone(pc.resolve_entry_file(self.root))
        put(self.root, ".claude/CLAUDE.md", "x")
        self.assertEqual(pc.resolve_entry_file(self.root), (".claude/CLAUDE.md", []))

    def test_link_leaving_the_root_is_not_an_entry(self):
        outside = put(self.tmp, "shared-rules.md", "x")
        os.symlink(outside, os.path.join(self.root, "CLAUDE.md"))
        self.assertIsNone(pc.resolve_entry_file(self.root))
        put(self.root, "AGENTS.md", "x")
        self.assertEqual(pc.resolve_entry_file(self.root), ("AGENTS.md", []))

    def test_directory_named_like_the_entry(self):
        os.makedirs(os.path.join(self.root, "CLAUDE.md"))
        self.assertIsNone(pc.resolve_entry_file(self.root))

    def test_spelling_on_a_case_insensitive_disk(self):
        put(self.root, "claude.md", "x")
        got = pc.resolve_entry_file(self.root)
        if os.path.exists(os.path.join(self.root, "CLAUDE.md")):
            self.assertEqual(got, ("claude.md", []))     # reported as stored
        else:
            self.assertIsNone(got)                        # a different file on this disk

    def test_accepts_path_objects(self):
        put(self.root, "CLAUDE.md", "x")
        self.assertEqual(pc.resolve_entry_file(Path(self.root)), ("CLAUDE.md", []))


class RuleFileTests(TmpCase):
    def build(self):
        r = self.root
        put(r, "CLAUDE.md", "\n".join([
            "# Project",
            "@STATUS.md",
            "Code, not an import: `@notes/skip.md`",
            "```",
            "@notes/skip2.md",
            "```",
            "@.env",
            "@img/logo.png",
            "@missing/file.md",
            "@~/outside.md",
            "",
            "<!-- pa:rules -->",
            "## Where to look",
            "- `docs/规范 conventions.md` — conventions",
            "- `docs/routed/` — a folder of rule files",
            "- `docs/absent.md`",
            "- before a release → `docs/not-routed.md`",
            "",
        ]))
        put(r, "STATUS.md", "now\n@imports/d1.md\n")
        put(r, "imports/d1.md", "@d2.md\n")
        put(r, "imports/d2.md", "@d3.md\n@../STATUS.md\n")          # cycle back
        put(r, "imports/d3.md", "@d4.md\n")
        put(r, "imports/d4.md", "@d5.md\n")
        put(r, "imports/d5.md", "too deep\n")
        put(r, "notes/skip.md", "x")
        put(r, "notes/skip2.md", "x")
        put(r, ".env", "API_KEY=x")
        put(r, "img/logo.png", b"\x89PNG\r\n\x1a\n\0\0")
        put(r, "docs/规范 conventions.md", "rules\n@../docs/from-routed.md\n")
        put(r, "docs/from-routed.md", "x")
        put(r, "docs/not-routed.md", "named after other words: description, not a route")
        put(r, "docs/routed/b.md", "x")
        put(r, "docs/routed/a.md", "x")
        put(r, "docs/routed/data.csv", "x")
        put(r, "sub/unit b/CLAUDE.md", "unit rules\n@local.md\n")
        put(r, "sub/unit b/local.md", "x")
        put(r, "sub/unit a/CLAUDE.md", "x")
        put(r, ".claude/rules/z-style.md", "always\n")
        put(r, ".claude/rules/topic/a-scoped.md", "---\npaths:\n  - \"src/**\"\n---\nscoped\n")
        put(r, ".claude/rules/notes.txt", "not md")
        put(r, "vendor/up/.git/HEAD", "x")
        put(r, "vendor/up/CLAUDE.md", "upstream rules")
        put(r, "node_modules/p/CLAUDE.md", "x")
        put(r, ".claude/project-architect/CLAUDE.md", "x")
        put(r, "extra/manual.md", "x")
        os.symlink("CLAUDE.md", os.path.join(r, "AGENTS.md"))
        return r

    def test_order_and_membership(self):
        r = self.build()
        got = pc.find_rule_files(r, extra=["extra/manual.md", "extra/none.md", "../x.md",
                                           "CLAUDE.md", "/abs.md"])
        self.assertEqual(got, [
            "CLAUDE.md",
            "sub/unit a/CLAUDE.md", "sub/unit b/CLAUDE.md",
            ".claude/rules/topic/a-scoped.md", ".claude/rules/z-style.md",
            "STATUS.md", "sub/unit b/local.md",
            "imports/d1.md", "imports/d2.md", "imports/d3.md",
            "docs/规范 conventions.md", "docs/routed/a.md", "docs/routed/b.md",
            "docs/from-routed.md",
            "extra/manual.md",
        ])
        self.assertEqual(len(got), len(set(got)))

    def test_details(self):
        r = self.build()
        d = {x["path"]: x for x in pc.rule_file_details(r)}
        self.assertEqual(d["CLAUDE.md"]["via"], "entry")
        self.assertEqual(d["CLAUDE.md"]["aliases"], ["AGENTS.md"])
        self.assertTrue(d["CLAUDE.md"]["always_on"])
        self.assertEqual((d["STATUS.md"]["via"], d["STATUS.md"]["source"], d["STATUS.md"]["depth"]),
                         ("import", "CLAUDE.md", 1))
        self.assertTrue(d["STATUS.md"]["always_on"])
        self.assertEqual(d["imports/d3.md"]["depth"], 4)
        self.assertEqual(d["imports/d3.md"]["source"], "imports/d2.md")
        self.assertTrue(d["imports/d3.md"]["always_on"])
        self.assertNotIn("imports/d4.md", d)
        self.assertEqual(d["sub/unit a/CLAUDE.md"]["via"], "nested")
        self.assertFalse(d["sub/unit a/CLAUDE.md"]["always_on"])
        self.assertFalse(d["sub/unit b/local.md"]["always_on"])        # imported by an on-touch file
        self.assertTrue(d[".claude/rules/z-style.md"]["always_on"])
        self.assertFalse(d[".claude/rules/topic/a-scoped.md"]["always_on"])
        self.assertEqual((d["docs/规范 conventions.md"]["via"], d["docs/规范 conventions.md"]["source"]),
                         ("routed", "CLAUDE.md"))
        self.assertFalse(d["docs/规范 conventions.md"]["always_on"])
        self.assertEqual(d["docs/from-routed.md"]["via"], "import")
        scopes = {x["path"]: x["scope"] for x in pc.rule_file_details(r)}
        self.assertEqual(scopes["CLAUDE.md"], "")
        self.assertEqual(scopes["sub/unit b/CLAUDE.md"], "sub/unit b")
        self.assertEqual(scopes["sub/unit b/local.md"], "sub/unit b")     # imported: its importer's
        self.assertEqual(scopes["docs/规范 conventions.md"], "")
        self.assertEqual(scopes[".claude/rules/z-style.md"], "")
        self.assertEqual(scopes["imports/d2.md"], "")
        for absent in [".env", "img/logo.png", "notes/skip.md", "notes/skip2.md", "vendor/up/CLAUDE.md",
                       "node_modules/p/CLAUDE.md", ".claude/project-architect/CLAUDE.md",
                       ".claude/rules/notes.txt", "docs/routed/data.csv", "AGENTS.md",
                       "docs/not-routed.md"]:
            self.assertNotIn(absent, d, absent)

    def test_extra_is_listed_last_with_its_own_imports(self):
        r = self.build()
        put(r, "extra/manual.md", "@more.md\n")
        put(r, "extra/more.md", "x")
        got = pc.find_rule_files(r, extra=("extra/manual.md",))
        self.assertEqual(got[-2:], ["extra/manual.md", "extra/more.md"])

    def test_agents_real_file_with_claude_links_in_subfolders(self):
        r = self.root
        put(r, "AGENTS.md", "root\n")
        os.symlink("AGENTS.md", os.path.join(r, "CLAUDE.md"))
        put(r, "unit/AGENTS.md", "unit\n")
        os.symlink("AGENTS.md", os.path.join(r, "unit", "CLAUDE.md"))
        put(r, "plain/AGENTS.md", "no link here\n")
        put(r, "other/CLAUDE.md", "claude only\n")
        self.assertEqual(pc.find_rule_files(r),
                         ["AGENTS.md", "other/CLAUDE.md", "plain/AGENTS.md", "unit/AGENTS.md"])

    def test_claude_only_project_ignores_nested_agents_files(self):
        r = self.root
        put(r, "CLAUDE.md", "root\n")
        put(r, "unit/AGENTS.md", "for another agent\n")
        put(r, "unit/CLAUDE.md", "unit\n")
        self.assertEqual(pc.find_rule_files(r), ["CLAUDE.md", "unit/CLAUDE.md"])

    def test_nested_link_leaving_the_root_is_dropped(self):
        r = self.root
        put(r, "CLAUDE.md", "root\n")
        outside = put(self.tmp, "shared.md", "x")
        os.makedirs(os.path.join(r, "unit"))
        os.symlink(outside, os.path.join(r, "unit", "CLAUDE.md"))
        self.assertEqual(pc.find_rule_files(r), ["CLAUDE.md"])

    def test_pa_rules_table_and_file_relative_paths(self):
        r = self.root
        put(r, "CLAUDE.md", "<!-- pa:rules -->\n| when | read |\n|---|---|\n"
                            "| naming | `ref/naming.md` |\n| style | `ref/style.md`, `ref/none.md` |\n")
        put(r, "ref/naming.md", "<!-- pa:rules -->\n- `deeper.md`\n")       # relative to ref/
        put(r, "ref/deeper.md", "x")
        put(r, "ref/style.md", "x")
        self.assertEqual(pc.find_rule_files(r),
                         ["CLAUDE.md", "ref/naming.md", "ref/style.md", "ref/deeper.md"])

    def test_no_entry_file_still_finds_nested_and_rules(self):
        r = self.root
        put(r, "unit/CLAUDE.md", "x")
        put(r, ".claude/rules/a.md", "x")
        self.assertEqual(pc.find_rule_files(r), ["unit/CLAUDE.md", ".claude/rules/a.md"])
        self.assertEqual([d["via"] for d in pc.rule_file_details(r)], ["nested", "rules"])

    def test_configured_state_dir(self):
        r = self.root
        put(r, "CLAUDE.md", "x")
        put(r, "meta/pa/CLAUDE.md", "state copy")
        cfg = pc.load_config(r)
        self.assertIn("meta/pa/CLAUDE.md", pc.find_rule_files(r, config=cfg))
        cfg["state_dir"] = "meta/pa"
        self.assertEqual(pc.find_rule_files(r, config=cfg), ["CLAUDE.md"])


class NestedRuleFileTests(TmpCase):
    """Where a CLAUDE.md in a subfolder is, and is not, taken for a rule file."""

    def test_dot_directories_archive_protected_and_excluded_places(self):
        r = self.root
        put(r, "CLAUDE.md", "\n".join([
            "# P",
            "<!-- pa:archive -->",
            "- `_归档_/` — superseded",
            "- kept forever, see `live/`",                      # not the opening token: no area
            "",
            "<!-- pa:protected -->",
            "- `sources/raw/` — never edited",
            "- `**/frozen/`",
            "- `locked.md`",
            "",
        ]))
        put(r, "live/CLAUDE.md", "live unit\n")
        put(r, "live/deep/er/CLAUDE.md", "deeper unit\n")
        put(r, ".claude/templates/skeleton/CLAUDE.md", "a template, not a rule file\n")
        put(r, ".agents/skills/x/CLAUDE.md", "another agent's skill\n")
        put(r, "live/.hidden/CLAUDE.md", "x\n")
        put(r, "_归档_/2024/old-project/CLAUDE.md", "a copy of another project\n")
        put(r, "sources/raw/dump/CLAUDE.md", "as received\n")
        put(r, "live/frozen/CLAUDE.md", "x\n")
        put(r, "third-party/tool/CLAUDE.md", "x\n")
        put(r, "third-party/tool/.git/HEAD", "ref\n")
        put(r, "samples/a/CLAUDE.md", "x\n")
        put(r, "locked.md/CLAUDE.md", "x\n")                  # a directory matched by name
        self.assertEqual(pc.find_rule_files(r),
                         ["CLAUDE.md", "live/CLAUDE.md", "live/deep/er/CLAUDE.md",
                          "samples/a/CLAUDE.md"])
        put(r, ".claude/project-architect/config.json",
            json.dumps({"rule_scan_exclude": ["samples/", "**/er/CLAUDE.md"]}))
        self.assertEqual(pc.find_rule_files(r), ["CLAUDE.md", "live/CLAUDE.md"])

    def test_protected_file_glob_does_not_hide_the_rule_file_itself(self):
        r = self.root
        put(r, "CLAUDE.md", "<!-- pa:protected -->\n- `**/CLAUDE.md`\n- `*.md`\n")
        put(r, "unit/CLAUDE.md", "x\n")
        self.assertEqual(pc.find_rule_files(r), ["CLAUDE.md", "unit/CLAUDE.md"])

    def test_pa_rules_brings_an_excluded_file_back(self):
        r = self.root
        put(r, "CLAUDE.md", "<!-- pa:rules -->\n- `.claude/templates/skeleton/CLAUDE.md`\n"
                            "- `.claude/references/`\n")
        put(r, ".claude/templates/skeleton/CLAUDE.md", "template\n")
        put(r, ".claude/references/protocols.md", "x\n")
        d = {x["path"]: x for x in pc.rule_file_details(r)}
        self.assertEqual(sorted(d), [".claude/references/protocols.md",
                                     ".claude/templates/skeleton/CLAUDE.md", "CLAUDE.md"])
        self.assertEqual(d[".claude/templates/skeleton/CLAUDE.md"]["via"], "routed")
        # named like the entry file and kept in a subfolder: it speaks about that folder
        self.assertEqual(d[".claude/templates/skeleton/CLAUDE.md"]["scope"],
                         ".claude/templates/skeleton")
        self.assertEqual(d[".claude/references/protocols.md"]["scope"], "")

    def test_areas_declared_by_routed_imported_and_parent_rule_files(self):
        r = self.root
        put(r, "CLAUDE.md", "@STATUS.md\n<!-- pa:rules -->\n- `docs/rules.md`\n")
        put(r, "STATUS.md", "<!-- pa:archive -->\n- `old/`\n")
        put(r, "docs/rules.md", "<!-- pa:protected -->\n- `vault/`\n")
        put(r, "old/x/CLAUDE.md", "x\n")
        put(r, "vault/y/CLAUDE.md", "x\n")
        put(r, "unit/CLAUDE.md", "<!-- pa:archive -->\n- `past/`\n\n<!-- pa:protected -->\n- `raw/`\n")
        put(r, "unit/past/p/CLAUDE.md", "x\n")
        put(r, "unit/raw/CLAUDE.md", "x\n")
        put(r, "unit/now/CLAUDE.md", "x\n")
        put(r, "past/CLAUDE.md", "the root's own past/ is not the unit's\n")
        self.assertEqual(pc.find_rule_files(r),
                         ["CLAUDE.md", "past/CLAUDE.md", "unit/CLAUDE.md", "unit/now/CLAUDE.md",
                          "STATUS.md", "docs/rules.md"])

    def test_parent_is_read_before_child_whatever_the_sort_order(self):
        r = self.root
        put(r, "CLAUDE.md", "x\n")
        put(r, "u/CLAUDE.md", "<!-- pa:archive -->\n- `0-old/`\n")     # "0-old" sorts before "CLAUDE.md"
        put(r, "u/0-old/CLAUDE.md", "x\n")
        self.assertEqual(pc.find_rule_files(r), ["CLAUDE.md", "u/CLAUDE.md"])


class RuleAreaTests(TmpCase):
    def test_archive_protected_and_discard_lists(self):
        r = self.root
        put(r, "CLAUDE.md", "\n".join([
            "<!-- pa:archive -->",
            "## Old things",
            "- `Archive/` — superseded",
            "- `归档/2024`",
            "- `not-there/`",
            "- `*.bak` is a glob, not a directory",
            "- never delete; superseded items move to `elsewhere/`",
            "",
            "<!-- pa:protected -->",
            "- `sources/raw/` — never edited",
            "- never delete; move to `archive/`",
            "- `**/STATUS.md`, `*.key`",
            "",
            "<!-- pa:discard -->",
            "- `__pycache__/` — byte code",
            "- `build/`",
            "",
            "<!-- pa:discard -->",
            "| not | a | list |",
            "|---|---|---|",
            "| `ignored/` | x | y |",
            "",
        ]))
        os.makedirs(os.path.join(r, "archive"))                 # on disk in lower case
        os.makedirs(os.path.join(r, "归档", "2024"))
        a = pc.rule_areas(r)
        insensitive = os.path.exists(os.path.join(r, "ARCHIVE"))
        self.assertEqual(a["archive"], ["archive" if insensitive else "Archive", "归档/2024",
                                        "not-there"])
        self.assertEqual(a["protected"], [("sources/raw/", ""), ("**/STATUS.md", ""), ("*.key", "")])
        self.assertEqual(a["discard"], [("__pycache__/", ""), ("build/", "")])
        self.assertEqual(sorted(a), ["archive", "discard", "protected"])

    def test_nested_rule_file_speaks_about_its_own_folder(self):
        r = self.root
        put(r, "CLAUDE.md", "# P\n")
        put(r, "unit/CLAUDE.md", "<!-- pa:archive -->\n- `old/`\n- `shared-old/`\n\n"
                                 "<!-- pa:protected -->\n- `raw/`\n\n"
                                 "<!-- pa:discard -->\n- `cache/`\n")
        os.makedirs(os.path.join(r, "unit", "old"))
        os.makedirs(os.path.join(r, "shared-old"))              # only the root has this one
        a = pc.rule_areas(r)
        self.assertEqual(a["archive"], ["unit/old", "shared-old"])
        # protected: under both readings, so that neither is touched
        self.assertEqual(a["protected"], [("raw/", "unit"), ("raw/", "")])
        self.assertEqual(a["discard"], [("cache/", "unit")])
        self.assertEqual(pc.scoped_glob_match(a["discard"], "unit/cache/x"), "cache/")
        self.assertIsNone(pc.scoped_glob_match(a["discard"], "cache/x"))
        self.assertEqual(pc.rule_areas(r, details=pc.rule_file_details(r)), a)

    def test_no_rule_files(self):
        self.assertEqual(pc.rule_areas(self.root), {"archive": [], "protected": [], "discard": []})


class DiscardListedTests(TmpCase):
    def build(self, rules):
        r = self.root
        put(r, "CLAUDE.md", "# P\n<!-- pa:discard -->\n" + "".join("- `%s`\n" % g for g in rules))
        put(r, "src/__pycache__/m.pyc", "x")
        put(r, "src/deep/__pycache__/n.pyc", "x")
        put(r, "node_modules/pkg/index.js", "x")
        put(r, "node_modules/pkg/__pycache__/z.pyc", "x")
        put(r, "tools/myenv/pyvenv.cfg", "x")
        put(r, ".DS_Store", "x")
        put(r, "src/.DS_Store", "x")
        put(r, "src/keep.py", "x")
        put(r, ".git/config", "x")
        put(r, ".git/__pycache__/g.pyc", "x")
        put(r, ".claude/project-architect/trash/20260102-030405/__pycache__/t.pyc", "x")
        put(r, "vendor/up/.git/HEAD", "x")
        put(r, "vendor/up/__pycache__/u.pyc", "x")
        return r

    def listed(self, r):
        return [(e.rel, e.kind) for e in
                pc.iter_discard_listed(r, pc.rule_areas(r)["discard"])]

    def test_hidden_names_a_discard_glob_lists_are_found(self):
        r = self.build(["__pycache__/", "node_modules", ".DS_Store", "tools/myenv/"])
        self.assertEqual(self.listed(r), [
            (".DS_Store", "file"),
            ("node_modules", "dir"),                 # yielded whole, never entered
            ("src/.DS_Store", "file"),
            ("src/__pycache__", "dir"),
            ("src/deep/__pycache__", "dir"),
            ("tools/myenv", "dir"),                  # a virtualenv known by its pyvenv.cfg
        ])
        # still hidden from the ordinary walk
        rels = [e.rel for e in pc.iter_entries(r, dirs=True)]
        for rel in ("src/__pycache__", "node_modules", ".DS_Store", "tools/myenv"):
            self.assertNotIn(rel, rels)

    def test_nothing_without_a_matching_glob(self):
        r = self.build(["build/", "*.pyc", "__pycache__/*.pyc", "src/keep.py"])
        self.assertEqual(self.listed(r), [])
        self.assertEqual(list(pc.iter_discard_listed(r, [])), [])
        self.assertEqual(list(pc.iter_discard_listed(r, None)), [])

    def test_repository_data_and_state_are_never_listed(self):
        r = self.build([".git", ".git/", "**/.git/**", ".claude/project-architect/", "*", "**"])
        got = [rel for rel, _ in self.listed(r)]
        self.assertEqual(got, [".DS_Store", "node_modules", "src/.DS_Store", "src/__pycache__",
                               "src/deep/__pycache__", "tools/myenv"])
        for rel in got:
            self.assertFalse(rel.startswith((".git", ".claude/project-architect", "vendor/up")), rel)

    def test_scope_of_a_nested_rule_file(self):
        r = self.build([])
        put(r, "src/CLAUDE.md", "<!-- pa:discard -->\n- `__pycache__/`\n")
        put(r, "other/__pycache__/o.pyc", "x")
        self.assertEqual(self.listed(r), [("src/__pycache__", "dir"),
                                          ("src/deep/__pycache__", "dir")])

    def test_symlink_named_like_a_cache_is_not_followed(self):
        r = self.build(["__pycache__"])
        os.symlink(self.tmp, os.path.join(r, "tools", "__pycache__"))
        got = dict(self.listed(r))
        self.assertEqual(got["tools/__pycache__"], "symlink")

    def test_fingerprint_sees_a_listed_cache_come_and_go(self):
        r = self.root
        put(r, "CLAUDE.md", "# P\n<!-- pa:discard -->\n- `__pycache__/`\n")
        put(r, "src/a.py", "x")
        base = pc.fingerprint(r)
        put(r, "node_modules/p/i.js", "x")                      # hidden and not listed
        os.makedirs(os.path.join(r, ".git"))
        self.assertEqual(pc.fingerprint(r), base)
        put(r, "src/__pycache__/a.pyc", "x")                    # hidden but listed
        with_cache = pc.fingerprint(r)
        self.assertNotEqual(with_cache, base)
        put(r, "src/__pycache__/b.pyc", "y")                    # its content is not tracked
        self.assertEqual(pc.fingerprint(r), with_cache)
        shutil.rmtree(os.path.join(r, "src", "__pycache__"))
        self.assertEqual(pc.fingerprint(r), base)


class TokenShapeTests(unittest.TestCase):
    """Strings in backticks that look like paths and are not."""

    def toks(self, text):
        return [t for t, _, _ in pc.path_tokens(text)]

    def test_attributes_and_bare_extensions(self):
        for span in [".length", ".binary", ".json", ".first", ".item", ".slxc", ".hermes",
                     "process.env", "console.log", "math.log", "this.key", "item.pages",
                     "self.lock", "config.service", "os.env", "cs.AI", "stat.ML", "eess.SP",
                     "10.1109/", "10.23919/", "1.2.3/", ".m+.slx", ".slx/.m", ".png & .pdf"]:
            self.assertEqual(self.toks("the `%s` thing" % span), [], span)

    def test_real_names_of_the_same_shape_stay(self):
        for span in [".gitignore", ".editorconfig", ".prettierrc", ".dockerignore", ".gitkeep",
                     ".env", ".claude", ".github", ".env.example", ".mcp.json",
                     "app.log", "server.log", "error_2026.log", "Cargo.lock", "yarn.lock",
                     "data.db", "prod.env", "main.go", "logo.ai", "2026/", "v1.2/notes.md",
                     "config.properties", "plot.m", "util.h"]:
            self.assertEqual(self.toks("the `%s` thing" % span), [span], span)


# ------------------------------------------------------------------- module

class ModuleTests(TmpCase):
    def run_cli(self, *args, **kw):
        return subprocess.run([sys.executable, "-B", str(SCRIPTS / "pa_common.py")] + list(args),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)

    def test_help(self):
        res = self.run_cli("--help")
        self.assertEqual(res.returncode, 0)
        self.assertIn(b"fingerprint", res.stdout)

    def test_cli_redact(self):
        secret = fake("ghp_")
        res = self.run_cli("redact", input=("token is %s\n" % secret).encode())
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.decode(), "token is %s\n" % pc.REDACTED)

    def test_cli_fingerprint_and_rule_files(self):
        put(self.root, "CLAUDE.md", "x")
        res = self.run_cli("fingerprint", "--root", self.root)
        self.assertEqual(res.stdout.decode().strip(), pc.fingerprint(self.root))
        res = self.run_cli("rule-files", "--root", self.root)
        self.assertEqual(json.loads(res.stdout.decode())[0]["path"], "CLAUDE.md")
        self.assertEqual(os.listdir(self.root), ["CLAUDE.md"])

    def test_cli_malformed_config_exit_code(self):
        put(self.root, ".claude/project-architect/config.json", "{")
        res = self.run_cli("config", "--root", self.root)
        self.assertEqual(res.returncode, 4)
        self.assertIn(b"config.json", res.stderr)

    def test_source_is_generic_and_portable(self):
        src = (SCRIPTS / "pa_common.py").read_text(encoding="utf-8")
        home = os.path.expanduser("~")
        self.assertNotIn(home, src)
        self.assertNotIn(os.path.basename(home), src)
        self.assertNotIn("/Users/", src)
        self.assertNotIn("/home/", src)
        # must parse with the Python 3.9 grammar (no match statement and the like)
        import ast
        ast.parse(src, feature_version=(3, 9))

    def test_constants(self):
        self.assertEqual(pc.DEFAULT_STATE_DIR, ".claude/project-architect")
        for name in (".git", "node_modules", "__pycache__", ".venv", "venv"):
            self.assertIn(name, pc.SKIP_DIR_NAMES)
        self.assertIn(".DS_Store", pc.SKIP_FILE_NAMES)
        self.assertEqual(len(pc.ACTION_CLASSES), 7)
        self.assertEqual(len(pc.MARKERS), 11)
        for name in ("pa:units", "pa:shared", "pa:check"):
            self.assertIn(name, pc.MARKERS)
        self.assertEqual(pc.MAX_IMPORT_DEPTH, 4)
        for g in (".env*", "*.key", "*.pem", ".mcp.json", "*sa-key*", "*-key.json"):
            self.assertIn(g, pc.CREDENTIAL_GLOBS)


if __name__ == "__main__":
    unittest.main()
