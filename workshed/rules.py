"""What may leave your computer, by name and by content.

A job runs other people's programs (every npm or pip package is one) on a machine with internet access. So a file that holds a
key does not go there. `why_name` looks at a path, `why_body` at the bytes; both answer with the reason a file stays, or None.
A project can let a file through by naming it in its `.workshed.toml`.
"""
import base64
import fnmatch
import re

# Folders that are made again by a build. They stay when git does not track them, also when .gitignore forgot them.
BUILT = ("node_modules", ".venv", "venv", "__pycache__", ".next", ".cache", ".tox", ".nox", ".gradle", ".terraform",
         ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git", "workshed-out")
# Names of secrets. They count for new files only. What git tracks is judged by its content: a tracked `.env` mostly holds
# defaults everybody on the project has, and a tracked `tokens.json` is a design file.
SECRET = (".env", ".env.*", "*.env", "*credential*", "*secret*", "*passw*", "*api[-_]key*", "*oauth*", "*recovery*code*", "token.json", "*.token",
          "*.pem", "*.key", "*.p12", "*.pfx", "*.p8", "*.ppk", "*.asc", "*.gpg", "*.age", "*.jks", "*.keystore", "*.kdbx",
          "*.ovpn", "id_rsa*", "id_ed25519*", "id_ecdsa*", ".git-credentials", ".netrc", ".npmrc", ".yarnrc.yml", ".pypirc",
          ".pgpass", ".htpasswd", "rclone.conf", "kubeconfig*", "*service-account*.json", "*.tfvars", "*.tfstate*",
          ".*_history", ".ssh", ".aws", ".gnupg", ".docker", ".kube")
PLACES, TEXT = (".ssh", ".aws", ".gnupg", ".docker", ".kube"), (".md", ".mdx", ".rst")
FINE = (".example", ".sample", ".template", ".dist", ".pub")
# A new file that is data, not code: a dump somebody left lying there. `git add` says that it belongs to the project.
DATA = ("*.db", "*.db-*", "*.sqlite*", "*.sql", "*.dump", "*.bak", "*.har", "*.mbox", "*.eml", "*.vcf", "*.csv", "*.tsv",
        "*.jsonl", "*.ndjson", "*.parquet", "*.xls", "*.xlsx", "*.log", "*.zip", "*.tar", "*.tar.*", "*.tgz", "*.gz", "*.7z",
        "*.rar", "*.pdf", "*.doc", "*.docx")
CODE = (".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".vue", ".svelte", ".astro", ".css",
        ".scss", ".sass", ".less", ".html", ".svg", ".go", ".rs", ".rb", ".java", ".kt", ".kts", ".swift", ".c", ".h", ".cc",
        ".cpp", ".hpp", ".cs", ".php", ".lua", ".sh", ".bash", ".zig", ".ex", ".exs", ".erl", ".dart", ".scala", ".clj",
        ".proto", ".graphql", ".md", ".mdx", ".rst")

MEDIA = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".mp4", ".webm",
         ".wav", ".ogg", ".mov")                             # not looked into, as long as they are what they are called
# A password written out in a test is made up, and a certificate git tracks there is the test's. In texts and examples it is made up
# too, once git tracks them: a new one may be your own notes.
TESTS = re.compile(r"(?:^|[/._-])(?:tests?|testdata|testing|specs?|__tests__|__mocks__|mocks?|fixtures?|e2e|cypress)(?:[/._-]|$)")
SHOWS = re.compile(r"(?:^|[/._-])(?:examples?|samples?|docs?|playground|demos?|seeds?|changelog|readme|history)(?:[/._-]|$)|\.(?:md|mdx|rst|adoc)$")
LOCK = re.compile(r"\.lock$|[.-]lock\.(?:json|ya?ml)$|\.min\.js$|(?:^|/)\.yarn/|(?:^|/)go\.sum$")          # made by programs
CERTIFICATE = re.compile(r"\.(?:pem|key|crt|cert)$")

# Formats that are a key on sight: how each begins, and the whole of it. Looking only where one can begin makes this fast.
KEYS = [(name, starts, re.compile(rx)) for name, starts, rx in (
    ("a private key", (b"-----BEGIN ",),
     rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----(?:\\[nr]|[\s\"'+,])*+"
     rb"(?:[A-Z][A-Za-z-]{2,20}: [^\n\\]{0,200}(?:\\[nr]|[\s\"'+,])++){0,9}+[A-Za-z0-9+/=:-]{20}"),
    ("a PuTTY key", (b"PuTTY-User-Key-File-",), rb"PuTTY-User-Key-File-\d: [^\n]{0,200}\n(?:[^\n]{0,200}\n){2,60}?Private-Lines: \d"),
    ("an age key", (b"AGE-SECRET-KEY-1",), rb"AGE-SECRET-KEY-1[0-9A-Z]{58}"),
    ("an AWS key", (b"AKIA", b"ASIA"), rb"\b(?:AKIA|ASIA)(?![A-Z0-9]*EXAMPLE)[A-Z0-9]{16}\b"),
    ("a GitHub token", (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_"),
     rb"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{60})"),
    ("a GitLab token", (b"glpat-",), rb"\bglpat-[\w-]{20}"),
    ("a Slack token", (b"xox",), rb"\bxox[abeoprs]-[0-9A-Za-z-]{20}"),
    ("a Slack webhook", (b"hooks.slack.com/services/T",), rb"hooks\.slack\.com/services/T\w{6,}/B\w{6,}/\w{20}"),
    ("a Discord webhook", (b"/api/webhooks/",), rb"/api/webhooks/\d{17,20}/[\w-]{60}"),
    ("a Telegram bot token", (b":AA",), rb"(?<=\d{8}):AA[\w-]{33}\b"),
    ("a Stripe key", (b"sk_live_", b"rk_live_", b"whsec_"), rb"\b(?:[sr]k_live_[0-9A-Za-z]{20}|whsec_[0-9A-Za-z+/]{32})"),
    ("a Google key", (b"AIza", b"GOCSPX-"), rb"\b(?:AIza[\w-]{35}(?![\w-])|GOCSPX-[\w-]{28})"),
    ("an Anthropic key", (b"sk-ant-",), rb"\bsk-ant-[\w-]{24}"),
    ("an OpenAI key", (b"sk-",), rb"\bsk-(?:(?:proj-|svcacct-|admin-)[\w-]{40}|[A-Za-z0-9]{20}T3BlbkFJ)"),
    ("an OpenRouter key", (b"sk-or-v1-",), rb"\bsk-or-v1-[0-9a-f]{40}"),
    ("a Hugging Face token", (b"hf_",), rb"\bhf_[A-Za-z]{34}\b"),
    ("a Groq or xAI key", (b"gsk_", b"xai-"), rb"\b(?:gsk_[A-Za-z0-9]{48}|xai-[A-Za-z0-9]{70})"),
    ("an npm token", (b"npm_",), rb"\bnpm_[A-Za-z0-9]{36}\b"),
    ("a PyPI token", (b"pypi-AgEIcHlwaS5vcmc",), rb"pypi-AgEIcHlwaS5vcmc[\w-]{50}"),
    ("a SendGrid key", (b"SG.",), rb"\bSG\.[\w-]{22}\.[\w-]{43}"),
    ("a Twilio key", (b"SK",), rb"\bSK[0-9a-f]{32}\b"),
    ("a DigitalOcean token", (b"dop_v1_", b"doo_v1_", b"dor_v1_"), rb"\bdo[opr]_v1_[0-9a-f]{64}"),
    ("a Shopify token", (b"shpat_", b"shpca_", b"shppa_", b"shpss_"), rb"\bshp(?:at|ca|pa|ss)_[0-9a-fA-F]{32}"),
    ("a Tailscale key", (b"tskey-",), rb"\btskey-(?:auth|api|client)-\w{8,}-\w{20}"),
    ("a Supabase or Databricks token", (b"sbp_", b"dapi"), rb"\b(?:sbp_[0-9a-f]{40}|dapi[0-9a-f]{32})\b"),
    ("a Vault token", (b"hvs.",), rb"\bhvs\.[\w-]{60}"),
    ("an Azure storage key", (b"AccountKey=",), rb"AccountKey=[A-Za-z0-9+/]{86}=="),
)]
# A private key that was put into base64 once more, as in a kubeconfig: how PRIVATE KEY looks there, which depends on where it
# begins; how many letters before that the unpacking has to start; and how many bytes of other text that brings along.
PACKED = ((b"UFJJVkFURSBLRV", 0, 0), (b"BSSVZBVEUgS0VZ", 2, 1), (b"QUklWQVRFIEtFW", 3, 2))

# A password or token written out beside its name (DB_PASSWORD = "..."), or inside an address. What a program fills in
# (${X}, <here>), a path and an address are none. In code an unquoted word is a variable unless its line ends there, and a
# quoted text with a space is a label. One that is plainly made up may go: it says so, or it is only such a word with digits.
WRITTEN = re.compile(rb"""(?imx) (?P<name> passw(?:or)?d | passwd | passphrase | pwd | (?<![a-z])pass | secret(?:[_-]?key)? |
    token | (?:api|access|private)[_-]?key) s? (?:[_-](?:prod\w*|stag\w*|dev\w*|live|main|master|value|\d+))?+
    ["']?+ [ \t]*+(?:=>|[:=])[ \t]*+
    (?: [bfru]{0,2} (?P<q>["'`]) (?P<quoted> (?: (?!(?P=q))[^\n\\] | \\. ){6,4096}+ ) (?P=q)
      | (?P<bare> [^"'`\s,;&|()\[\]{}<>]{6,1024}+ ) (?: (?P<alone>[ \t]*$) | (?=[\s;&|]) | (?=[^"'`,()\[\]{}<>]) ) )""")
BEARER = re.compile(rb"(?i)bearer\s+([\w.~+/=-]{20,4096})")
FILLED = re.compile(rb"\$\{[^}]*\}|\$\([^)]*\)|\{[^}]*\}|<[^>]*>|%\w+%|^\$\w+$")
NO_WORD = re.compile(rb"(?i)https?:|[?.~@),;:]|.*(?:a-z|0-9|\\[wsd])")          # an address, a path, a rate, a pattern
# With a slash in it: a path when it is all in small letters, has no digit or ends like a file. Else base64, as many keys are.
A_PATH = re.compile(rb"/?[a-z0-9_.@#:*-]+(?:/[a-z0-9_.@#:*-]*)+$|/?[\w.@#:*-]+(?:/[\w.@#:*-]*)*\.[A-Za-z]{1,5}$")
MARKED = re.compile(rb"(?i)<(passw(?:or)?d|passphrase|secret|token|api[_-]?key|secret[_-]?key|private[_-]?key)>([^<>\s]{6,4096}+)</")
NETRC = re.compile(rb"(?i)machine\s+\S{1,200}\s+login\s+\S{1,200}\s+password\s+(\S{6,200})")
LOGIN = re.compile(rb"""://(?P<user>[^\s:/@"'`<>{}$]{0,64}):(?P<word>[^\s@/${}<>"'`]+)@(?P<host>[\w.-]*)""")
MADE_UP = re.compile(rb"""(?ix) made-?up | fake | dummy | example | mock | placeholder | change-?me | your[_-] | x{4} | \*{3} |
    not-?(?:a-?)?real | ^\S{1,5}$ | ^\W*(?:abc|123)[a-z\d]{0,6}$ | ^\W*[a-z_]+_(?:token|password|secret|key)$ | ^[\W\d]*
    (?: (?:new|old|test|testing|wrong|bad|good|my|your|other|another|strong|weak|short|long|super|user|admin|valid|invalid|
         first|second|some|correct|incorrect|current|original|updated|local|dev|plain|hashed|secure|default) [\W_]?)*
    (?: pass(?:word|phrase)? | passwd | pwd | secret | token | key | hunter | postgres | mysql | redis | mongo | minio | root |
        admin | guest | rabbitmq | value | string ) (?: [\W_\d] | key | token | pass(?:word)? | value | hunter | admin )* $""")
NEAR = re.compile(rb"(?i)^$|^localhost$|^127\.|^0\.0\.0\.0$|^\[?::1|^[\w-]+$|\.(?:local|test|example|invalid|internal)$|(?:^|\.)example\.(?:com|org|net)$")
WORDS = (b"pass", b"pwd", b"secret", b"token", *(a + b + b"key" for a in (b"api", b"access", b"private") for b in (b"", b"_", b"-")))


def hit(globs, names) -> bool:
    return any(fnmatch.fnmatchcase(n, g) for n in names for g in globs)


def why_name(rel: str, tracked: bool) -> str | None:
    """Why a file with this name stays, or None."""
    parts = rel.lower().split("/")
    name = parts[-1]
    if tracked:
        return None
    if hit(BUILT, parts):
        return "built files"
    # secret_form.tsx is code and docs/api_keys.md is about keys, but passwords.md may be somebody's list
    if name.endswith(CODE) and not hit(PLACES, parts) and (not name.endswith(TEXT) or hit(("doc", "docs"), parts)):
        return None
    if hit(SECRET, parts) and not name.endswith(FINE):
        return "the name of a secret"
    if name.endswith(CODE):
        return None
    return "new data: `git add` it if the job needs it" if hit(DATA, [name]) else None


def found(rx, starts, text: bytes, within: bytes):
    """Every match of rx in text that begins where one of `starts` stands in `within` (text, or text in lower case)."""
    for start in starts:
        at = within.find(start)
        while at >= 0:
            if m := rx.match(text, at):
                yield m
            # Behind a long one, not in it: a file of nothing but such lines would take an hour.
            at = within.find(start, m.end() if m and m.end() - at > 500 else at + len(start))


def a_password(word: bytes) -> bool:
    """Whether this may be a real one: letters and something else, no address, no path, not plainly made up."""
    return len(word) > 5 and bool(re.search(rb"[A-Za-z]", word) and re.search(rb"[\d!@#$%^&*?+=~]", word)) and word.isascii() and \
        b" " not in word and not NO_WORD.match(word) and not MADE_UP.search(word) and \
        not (b"/" in word and len(word) < 300 and (A_PATH.match(word) or not re.search(rb"\d", word)))


def written(text: bytes, code: bool) -> str | None:
    """The name of a password or token that is written out in this text, or None."""
    low = text.lower()
    for m in found(LOGIN, (b"://",), text, text):
        word, near = m["word"], NEAR.search(m["host"])
        if not (MADE_UP.search(word) or word == m["user"] or near and word.isalpha()):
            return "in an address"
    for m in found(WRITTEN, WORDS, text, low):
        if a_password(FILLED.sub(b"", m["quoted"] or m["bare"]).strip()) and not (code and m["bare"] and m["alone"] is None):
            return m["name"].decode().lower()
    for rx, starts in ((MARKED, (b"<pass", b"<secret", b"<token", b"<api", b"<private")), (NETRC, (b"machine",)), (BEARER, (b"bearer",))):
        for m in found(rx, starts, text, low):
            if a_password(FILLED.sub(b"", m[m.lastindex])):
                return m[1].decode().lower() if rx is MARKED else "password" if rx is NETRC else "token"
    return None


def packed(text: bytes):
    """What follows each PRIVATE KEY that was put into base64 once more, unpacked."""
    for start, letters, other in PACKED:
        at = text.find(start)
        while at >= 0:
            piece = re.match(rb"[A-Za-z0-9+/]*", text[max(0, at - letters):at + 1000])[0]
            yield b"-----BEGIN " + base64.b64decode(piece[:len(piece) // 4 * 4])[other:]
            at = text.find(start, at + 1000)


def shaped_like_a_key(text: bytes) -> str | None:
    return next((name for name, starts, rx in KEYS if any(found(rx, starts, text, text))), None) or \
        (KEYS[0][0] if any(KEYS[0][2].match(p) for p in packed(text)) else None)


def as_utf8(body: bytes) -> bytes:
    """Windows writes many texts in UTF-16, where every second byte is empty: those are read too."""
    n, first, second = len(body[:4000]) // 2, body[:4000:2].count(0), body[1:4000:2].count(0)
    for order, mark, empty, full in (("utf-16-le", b"\xff\xfe", second, first), ("utf-16-be", b"\xfe\xff", first, second)):
        if body[:2] == mark or n > 8 and empty > 0.8 * n and full < 0.2 * n:
            return body.decode(order, "replace").encode(errors="replace")
    return body


def why_body(rel: str, body: bytes, tracked: bool) -> str | None:
    """Why a file with these bytes stays, or None."""
    body = as_utf8(body)
    low, binary = rel.lower(), b"\0" in body[:8192]
    if binary and low.endswith(MEDIA):
        return None
    test = bool(TESTS.search(low) or tracked and SHOWS.search(low))
    if (shape := shaped_like_a_key(body)) and not (tracked and test and CERTIFICATE.search(low) and shape == KEYS[0][0]):
        return f"holds something shaped like {shape}"
    if not (test or binary or LOCK.search(low)) and (word := written(body, code=low.endswith(CODE))):
        return f"a password or token is written out in it ({word})"
    return None
