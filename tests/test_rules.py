"""What may leave, by name and by content."""
import base64
import random
import string

import pytest
from made_up import HEX, WORD, made

from workshed import rules

J, DIGITS, BEGIN = "".join, string.digits, "-----" + "BEGIN "
REAL = {
    "a private key": f"{BEGIN}OPENSSH PRIVATE KEY-----\n{made(44)}",
    "an AWS key": J(["AK", "IA", made(16, string.ascii_uppercase)]),
    "a GitHub token": J(["gh", "p_", made(36)]),
    "a Slack token": J(["xo", "xb-", made(12, DIGITS), "-", made(12)]),
    "a Telegram bot token": J([made(9, DIGITS), ":AA", made(33)]),
    "a Stripe key": J(["sk_", "live_", made(24)]),
    "a Google key": J(["AI", "za", made(35)]),
    "an Anthropic key": J(["sk-", "ant-", "api03-", made(32)]),
    "an OpenAI key": J(["sk-", "proj-", made(48)]),
    "an npm token": J(["npm", "_", made(36)]),
    "a Tailscale key": J(["tskey-", "auth-", made(12), "-", made(24)]),
}


@pytest.mark.parametrize("kind", REAL)
@pytest.mark.parametrize("path", ["src/config.ts", "tests/test_api.py", "README.md", "data.json", "app.wasm"])
def test_a_key_stays_wherever_it_lies(kind, path):
    before = b"\0asm\0\0 " if path.endswith("wasm") else b"x = '"
    assert kind in rules.why_body(path, before + REAL[kind].encode() + b"'\n", tracked=True)


@pytest.mark.parametrize("line", [
    f'DB_PASSWORD = "{WORD}"', f"password: {made(9)}", f"API_KEY={made(16, HEX)}", f'"secret_key": "p9${made(7)}"',
    f"postgres://app:{made(8)}@db.example.com/prod", f"DATABASE_URL=mysql://root:{made(10)}@10.0.0.5/x", f"const authToken = '{made(16)}'"])
def test_a_password_written_out_stays(line):
    for path in ("src/settings.py", ".env", "config/app.yml"):
        assert rules.why_body(path, line.encode() + b"\n", tracked=True), (path, line)


@pytest.mark.parametrize("line", [
    'password = os.environ["DB_PASSWORD"]', "PASSWORD=${PASSWORD:?missing1}", "password: <your-password-1>", "PASSWORD=changeme123",
    "postgres://{0}:{0}@localhost:5432/app".format("postgres"), "redis://user:secret@redis", "https://example.com/reset?token=:id1",
    "token = response.json()['token1']", "secret: { type: String, required: true }", 'label: "Password must have 8 characters"',
    'password = "abc123"', 'TOKEN = "!real_csrf_token"', "token: 'active_storage/disk#update'", "tokens = '[A-Za-z0-9._~+/-]+=*'", 'const password = "NewPass123!"', "PASSWORD_MIN_LENGTH = 12345678"])
def test_ordinary_code_goes(line):
    for path in ("src/settings.py", "config/app.yml"):
        assert rules.why_body(path, line.encode() + b"\n", tracked=True) is None, (path, line)


def test_passwords_in_tests_and_texts_are_made_up():
    for path in ("tests/test_login.py", "src/login.spec.ts", "README.md", "docs/setup.rst", "pkg/auth_test.go", "e2e/fixtures/user.json"):
        assert rules.why_body(path, f'password = "{WORD}"\n'.encode(), tracked=True) is None, path
    for path in ("src/latest/login.py", "src/contest.py", "app/attestation.ts"):            # no tests, only called alike
        assert rules.why_body(path, f'password = "{WORD}"\n'.encode(), tracked=True), path


def test_new_notes_and_examples_are_read():
    """git does not know them: they may be your own."""
    for path, held in (("notes.md", True), ("demo/config.yml", True), ("docs/server.txt", True), ("tests/test_login.py", False)):
        assert bool(rules.why_body(path, f"password: {WORD}\n".encode(), tracked=False)) is held, path
        assert rules.why_body(path, f"password: {WORD}\n".encode(), tracked=True) is None, path


def test_labels_and_lock_files():
    for path, line in (("locales/de.json", '"password_reset": "Passwort vergessen? - {{app}}"'), ("locales/az.json", '"password": "\u015eifr\u0259niz1!"'),
                       ("i18n.lock", f"password: {made(32, HEX)}"), ("i18n.yaml", f"password_subject: {made(32, HEX)}")):
        assert rules.why_body(path, line.encode() + b"\n", tracked=True) is None, path
    assert rules.why_body("app/x.yaml", f"password_prod: {made(32, HEX)}\n".encode(), tracked=True)


def test_keys_in_other_clothes():
    """In base64 (a kubeconfig), with lines before the key, from PuTTY, in the two-byte letters of Windows, in XML."""
    begin, body = BEGIN, base64.b64encode(random.Random(1).randbytes(60)).decode()
    for kind in ("", "RSA ", "EC ", "DSA ", "OPENSSH ", "ENCRYPTED "):
        pem = f"{begin}{kind}PRIVATE KEY-----\n"
        for first in ("", "\n", "x\n", f"{begin}CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"):       # it may not be the first in there
            assert rules.shaped_like_a_key(b"client-key-data: " + base64.b64encode(f"{first}{pem}{body}\n".encode())) == "a private key", (kind, first)
        assert rules.shaped_like_a_key(f"{pem}Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,AB12\n\n{body}".encode()) == "a private key", kind
    assert rules.shaped_like_a_key(base64.b64encode(f"{begin}CERTIFICATE-----\n{body}".encode())) is None
    assert rules.shaped_like_a_key(f"PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\nComment: x\nPrivate-Lines: 1\n{body}\n".encode())
    line = f'DB_PASSWORD="{WORD}"\r\n'
    for order in ("utf-16", "utf-16-le", "utf-16-be"):
        assert rules.why_body("env.txt", line.encode(order), tracked=True), order
    assert rules.why_body("a/settings.xml", f"<password>{made(10)}!</password>".encode(), tracked=True)
    assert rules.why_body("a/settings.xml", b"<password>${env.PASS1}</password>", tracked=True) is None
    assert rules.shaped_like_a_key(base64.b64encode(b"about a PRIVATE KEY----- in general, and what to do with one")) is None
    assert rules.why_body("call.sh", f'curl -H "Authorization: Bearer {made(20)}"'.encode(), tracked=True)
    assert rules.why_body("call.sh", b'curl -H "Authorization: Bearer ${TOKEN_1}" # bearer authentication-for-everybody', tracked=True) is None
    assert rules.why_body("setup.txt", f"machine example.com login me password {made(10)}!".encode(), tracked=True)


def test_random_keys_are_not_taken_for_paths():
    """Base64 has slashes too."""
    chance = random.Random(7)
    keys = [base64.b64encode(chance.randbytes(size)).decode() for size in (30, 32, 400) for _ in range(700)]
    missed = [k for k in keys if not rules.why_body("app.yml", f"secret_key: {k}\n".encode(), tracked=True)]
    assert len(missed) < 12, missed[:5]
    for path in ("active_storage/disk", "/run/secrets/token1", "src/Components/Token1.tsx", "projects/p1/secrets/s2"):
        assert rules.why_body("app.yml", f"token: {path}\n".encode(), tracked=True) is None, path


def test_a_certificate_of_a_test():
    pem = REAL["a private key"].encode()
    assert rules.why_body("tests/certs/server.key", pem, tracked=True) is None
    assert rules.why_body("tests/certs/server.key", pem, tracked=False)
    assert rules.why_body("deploy/server.key", pem, tracked=True)
    assert rules.why_body("tests/account.json", pem, tracked=True)


@pytest.mark.parametrize("path", [".env", "app/.env.local", "id_ed25519", "certs/site.pem", ".npmrc", "gcp-credentials.json",
                                  ".aws/config", "infra/prod.tfvars", "node_modules/a/index.js", "sub/.venv/bin/python",
                                  "dump.sql", "users.csv", "backup.tar.gz", "app.sqlite3", "server.log",
                                  "passwords.md", "notes/recovery-codes.md", ".ssh/x.sh"])
def test_a_new_file_stays_by_its_name(path):
    assert rules.why_name(path, tracked=False)
    assert rules.why_name(path, tracked=True) is None           # what git knows is judged by its content


@pytest.mark.parametrize("path", ["src/secrets/page.tsx", "password_reset.py", ".env.example", "new.py", "package.json", "id.pub",
                                  "tests/snapshots/a.snap", "logo.png", "config.yaml", "docs/api_keys.md", "Makefile"])
def test_a_new_file_goes(path):
    assert rules.why_name(path, tracked=False) is None


def test_a_long_line_costs_no_time():
    import time
    for piece in (b"password=", b"://a:b", b"token: '", b"-----BEGIN ", b"sk-", b"a" * 50, b"LS0tLS1CRUdJTi", b"machine a login ", b"PuTTY-User-Key-File-3: \n",
                  f"{BEGIN}PRIVATE KEY-----\nA-b: ".encode(), b"token=a1/", b"<token>a", b"UFJJVkFURSBLRV", b"bearer ", b"token=" + b"a/" * 1990 + b"! "):
        start = time.perf_counter()
        rules.why_body("app.js", piece * (500_000 // len(piece)), tracked=True)
        assert time.perf_counter() - start < 5, piece[:40]


def test_a_password_with_any_sign_in_it():
    a, b = made(4), made(6, seed=6)
    for line in (f"DB_PASSWORD={a}#{b}", f"DB_PASSWORD={a}!{b}", f'DB_PASSWORD="{a}&{b[:3]};{b[3:]}"', f"db_password: {a}#{b}"):
        assert rules.why_body(".env.production", line.encode() + b"\n", tracked=True), line
