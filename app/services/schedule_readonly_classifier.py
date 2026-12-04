"""Conservative read-only allowlist for scheduled remote shell commands."""
from __future__ import annotations

import re
import shlex
from collections import deque
from collections.abc import Iterator

from app.services.live_trading_guard import _SAFE_ENV_ASSIGN, _awk_strip_literals, _git_option_is_safe


READONLY_REASON = "readonly_allowlist"
_SHELL_SYNTAX = re.compile(
    r'''(?P<literal>'[^']*'|"[^"\\$]*")'''
    r"|(?P<redirect>2>&1|2?>[ \t]*/dev/null)(?=$|[ \t\n;&|<>])"
    r"|(?P<separator>&&|\|\||[;|\n])"
    r'''|(?P<unsupported>['"<>$\\#*?{}\[\]~&()])'''
)
_SHELL_WORD_PART = re.compile(r'''(?P<quoted>'[^']*'|"[^"]*")|(?P<blank>[ \t]+)|[^ \t'"]+''')
_WORD_BOUNDARY = frozenset(" \t\n;&|<>")
_SUBSTITUTIONS = ("$(", "`", "<(", ">(")
# The AADS remote runner rewrites this text even inside a quoted shell argument.
_AADS_DEPLOY_REWRITE = re.compile(r"docker\s+restart\s+aads-server")
_DURATION = re.compile(r"[0-9]+[smhd]?|[0-9]+\.[0-9]+[smhd]?")
_ADJUSTMENT = re.compile(r"[+-]?[0-9]+")
_HOST_ARG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def _split_words(segment: str) -> list[str]:
    if len(segment) <= 4096:
        return shlex.split(segment)

    # The scanner has already ruled out escapes and unbalanced quotes. Decode
    # long words in chunks to avoid shlex appending each character to a string.
    words = []
    parts = []
    for match in _SHELL_WORD_PART.finditer(segment):
        if match.lastgroup == "blank":
            if parts:
                words.append("".join(parts))
                parts.clear()
        elif match.lastgroup == "quoted":
            parts.append(match[0][1:-1])
        else:
            parts.append(match[0])
    if parts:
        words.append("".join(parts))
    return words


def _segments(command: str) -> Iterator[list[str]]:
    """Yield shlex words for each simple command, preserving shell operator boundaries."""
    chunks = []
    start = 0
    pending = ""
    for match in _SHELL_SYNTAX.finditer(command):
        kind = match.lastgroup
        token = match[0]
        left, right = match.span()
        if kind == "literal":
            continue
        before = command[left - 1] if left else " "
        if kind == "unsupported":
            after = command[right] if right < len(command) else " "
            if token in "[]" and before in _WORD_BOUNDARY and after in _WORD_BOUNDARY:
                continue
            raise ValueError("unsupported_shell_syntax")
        chunks.append(command[start:left])
        start = right
        if kind == "redirect":
            # Quoted words and explicit file descriptors have different shell semantics.
            if (token.startswith("2") and before not in _WORD_BOUNDARY) or before.isdigit():
                raise ValueError("ambiguous_redirect")
            continue

        words = _split_words(" ".join(chunks))
        if words:
            yield words
            pending = token if token in {"&&", "||", "|"} else ""
        elif token != "\n" or len(chunks) > 1:
            raise ValueError("empty_segment")
        chunks.clear()

    chunks.append(command[start:])
    words = _split_words(" ".join(chunks))
    if words:
        yield words
    elif pending or len(chunks) > 1:
        raise ValueError("empty_segment")


def _unwrap(words: list[str]) -> deque[str]:
    """Consume only wrapper options whose operand positions are understood."""
    args = deque(words)
    while args and _SAFE_ENV_ASSIGN.fullmatch(args[0]):
        args.popleft()
    while args and args[0] in {"timeout", "env", "nice", "sudo"}:
        wrapper = args.popleft()
        if wrapper == "timeout":
            while args and args[0] in {"--foreground", "--preserve-status", "-k", "--kill-after"}:
                option = args.popleft()
                if option in {"-k", "--kill-after"} and not _DURATION.fullmatch(args.popleft()):
                    raise ValueError("timeout_option")
            if args and args[0] == "--":
                args.popleft()
            if not _DURATION.fullmatch(args.popleft()):
                raise ValueError("timeout_duration")
        elif wrapper == "env":
            if args and args[0] == "--":
                args.popleft()
            # Environment variables can change executable lookup, paging or client startup.
            while args and _SAFE_ENV_ASSIGN.fullmatch(args[0]):
                args.popleft()
        elif wrapper == "nice":
            if args and args[0] in {"-n", "--adjustment"}:
                args.popleft()
                if not _ADJUSTMENT.fullmatch(args.popleft()):
                    raise ValueError("nice_adjustment")
            if args and args[0] == "--":
                args.popleft()
        else:
            while args and args[0] in {"-n", "-H", "-u", "-g"}:
                if args.popleft() in {"-u", "-g"} and not _HOST_ARG.fullmatch(args.popleft()):
                    raise ValueError("sudo_option")
            if args and args[0] == "--":
                args.popleft()
    return args


def _next_option_value(remaining: Iterator[str]) -> str:
    value = next(remaining)
    if value.startswith("--"):
        raise ValueError("ambiguous_option_value")
    return value


def _parse_options(args, flags, values, *, stop_at_operand=False):
    """Return recognized option/value pairs and operands. Long names must be complete."""
    options = []
    operands = []
    remaining = iter(args)
    for arg in remaining:
        if arg == "--":
            operands.extend(remaining)
            break
        if arg == "-" or not arg.startswith("-"):
            operands.append(arg)
            if stop_at_operand:
                operands.extend(remaining)
                break
        elif arg.startswith("--"):
            name, equals, value = arg.partition("=")
            if name in values:
                options.append((name, value if equals else _next_option_value(remaining)))
            elif name not in flags or equals:
                raise ValueError("unsupported_option")
        else:
            for index, letter in enumerate(arg[1:], start=2):
                name = f"-{letter}"
                if name in values:
                    options.append((name, arg[index:] or _next_option_value(remaining)))
                    break
                if name not in flags:
                    raise ValueError("unsupported_option")
    return options, operands


_GIT_SUBCOMMANDS = frozenset({"rev-parse", "log", "status", "show", "diff", "ls-remote"})
_GIT_CONTEXT_OPTIONS = frozenset({"-C", "--git-dir", "--work-tree"})
_GIT_REV_PARSE_FLAGS = frozenset({
    "--abbrev-ref", "--git-common-dir", "--git-dir", "--is-bare-repository",
    "--is-inside-work-tree", "--show-prefix", "--show-toplevel", "--verify",
})


def _git_is_readonly(args: deque[str]) -> bool:
    while args:
        if args[0] in _GIT_CONTEXT_OPTIONS:
            args.popleft()
            args.popleft()
        elif args[0] == "--no-pager" or args[0].startswith(("--git-dir=", "--work-tree=")):
            args.popleft()
        else:
            break
    if not args or (subcommand := args.popleft()) not in _GIT_SUBCOMMANDS:
        return False
    for arg in args:
        if arg == "--" and subcommand != "ls-remote":
            break
        if arg.startswith("-") and arg != "--":
            if subcommand == "rev-parse" and arg in _GIT_REV_PARSE_FLAGS:
                continue
            if not _git_option_is_safe(arg):
                return False
        elif subcommand == "ls-remote" and "::" in arg:
            # Git's remote-helper syntax can dispatch a program.
            return False
    return True


_SYSTEMCTL_SUBCOMMANDS = frozenset({
    "show", "is-active", "is-enabled", "is-failed", "status", "list-units",
    "list-timers", "list-unit-files",
})
_SYSTEMCTL_FLAGS = frozenset("-a -l -q --all --failed --full --no-legend --no-pager --plain --quiet --system --user --value".split())
_SYSTEMCTL_VALUES = frozenset("-n -o -p -t --lines --output --property --state --type".split())
_JOURNAL_FLAGS = frozenset(
    "-b -e -f -k -m -q -r -x --dmesg --follow --merge --no-full --no-hostname "
    "--no-pager --no-tail --quiet --reverse --show-cursor --system --user --utc "
    "--disk-usage --list-boots --list-invocations --list-namespaces --header --verify".split()
)
_JOURNAL_VALUES = frozenset(
    "-D -F -g -n -o -p -S -t -u -U --after-cursor --cursor --directory --facility --field "
    "--file --grep --identifier --lines --output --output-fields --priority --since "
    "--unit --until --user-unit --namespace --verify-key".split()
)

_REDIS_SUBCOMMANDS = frozenset({"get", "ttl", "pttl", "exists", "type", "hget", "hgetall", "llen", "scard", "info"})
_REDIS_FLAGS = frozenset("-c --tls --raw --no-raw --no-auth-warning --json".split())
_REDIS_VALUES = frozenset("-h -p -s -n -a -u --user --pass --cacert --cacertdir --cert --key --sni".split())

_PSQL_FLAGS = frozenset(
    "-A -q -t -w -W -X -x --no-align --quiet --tuples-only --no-password "
    "--password --no-psqlrc --expanded --csv".split()
)
_PSQL_VALUES = frozenset("-c -U -d -h -p -F --command --username --dbname --host --port --field-separator".split())
_SQL_DISALLOWED = re.compile(
    r"\b(?:update|insert|delete|merge|alter|drop|truncate|create|grant|revoke|copy|vacuum|"
    r"reindex|cluster|call|do|lock|set|into|nextval|setval|pg_terminate_backend|pg_cancel_backend)\b"
    r"|\bfor\s+(?:key\s+share|share)\b",
    re.IGNORECASE,
)
_SQL_START = re.compile(r"(?:select|with)\b", re.IGNORECASE)
_SQL_TIMEOUT = re.compile(
    r"(?:set\s+local|set)\s+statement_timeout\s*(?:=|\bto\b)\s*"
    r"(?:[0-9]+|'[0-9]+(?:ms|s|min|h|d)?'|default)", re.IGNORECASE,
)
_SQL_TOKEN = re.compile(r"""'[^']*'|"[^"]*"|\w+|[^\s]""")
_SQL_PAREN_KEYWORDS = frozenset("select from where in as exists values and or not on having filter over".split())
_SQL_READ_FUNCTIONS = frozenset(
    "abs avg btrim cast ceil coalesce concat count current_setting date_part date_trunc "
    "extract floor greatest least length lower ltrim max min now nullif replace round "
    "rtrim split_part substring sum to_char upper".split()
)


def _sql_is_readonly(sql: str) -> bool:
    if any(text in sql for text in ("\\", "--", "/*", "$")):
        return False
    statements = sql.strip().removesuffix(";").split(";")
    for statement in statements:
        statement = statement.strip()
        if _SQL_TIMEOUT.fullmatch(statement):
            continue
        if not _SQL_START.match(statement) or _SQL_DISALLOWED.search(statement):
            return False
        # Unknown function calls can write even when the statement starts with SELECT.
        qualifier, dot, previous = "", "", ""
        for match in _SQL_TOKEN.finditer(statement):
            token = match[0].lower()
            if token in {"'", '"'}:
                return False
            if token == "(" and (previous.isidentifier() or previous.startswith('"')):
                if dot == "." and qualifier != "pg_catalog":
                    return False
                if previous not in _SQL_PAREN_KEYWORDS and previous not in _SQL_READ_FUNCTIONS:
                    return False
            qualifier, dot, previous = dot, previous, token
    return True


def _psql_is_readonly(args: deque[str]) -> bool:
    options, operands = _parse_options(args, _PSQL_FLAGS, _PSQL_VALUES)
    if len(operands) > 2 or not all(map(_HOST_ARG.fullmatch, operands)):
        return False
    queries = []
    for name, value in options:
        if name in {"-c", "--command"}:
            queries.append(value)
        elif name in {"-d", "--dbname"} and not _HOST_ARG.fullmatch(value):
            return False
    return bool(queries) and all(map(_sql_is_readonly, queries))


_AWK_SYNTAX = re.compile(r"[|@\\]|\b(?:system|getline|print|printf)\b|[;{}>]")


def _awk_is_readonly(args: deque[str]) -> bool:
    _, operands = _parse_options(args, (), {"-F", "-v"}, stop_at_operand=True)
    if not operands or any(arg.startswith("-") and arg != "-" for arg in operands[1:]):
        return False
    program = _awk_strip_literals(operands[0])
    if not program:
        return False
    printing = False
    for match in _AWK_SYNTAX.finditer(program):
        token = match[0]
        if token in {"|", "@", "\\", "system", "getline"} or (printing and token == ">"):
            return False
        if token in {";", "{", "}", "print", "printf"}:
            printing = token in {"print", "printf"}
    return True


_SED_ADDRESS = r"[0-9]+|\$|/[^/\\\n]*/"
_SED_PRINT = re.compile(rf"[pP=q]|(?:{_SED_ADDRESS})[pP=q]|(?:{_SED_ADDRESS}),(?:{_SED_ADDRESS})[pP=q]")
_SED_SUBSTITUTE = re.compile(r"s/[^/\\\n]*/[^/\\\n]*/[gip0-9]*")


def _sed_is_readonly(args: deque[str]) -> bool:
    if not args or args.popleft() != "-n":
        return False
    options, operands = _parse_options(args, {"-E", "-r"}, {"-e", "--expression"})
    scripts = [script for _, script in options] if options else operands[:1]
    return bool(scripts) and all(_SED_PRINT.fullmatch(s) or _SED_SUBSTITUTE.fullmatch(s) for s in scripts)


_SIMPLE_COMMANDS = frozenset(
    "ls stat df du cat head wc grep egrep echo ps uptime free whoami id cut tr test [".split()
)
_FIND_WRITES = frozenset("-delete -exec -execdir -ok -okdir -fprint -fprint0 -fprintf -fls".split())
_TAIL_FLAGS = frozenset("-q -v -z --quiet --silent --verbose --zero-terminated".split())
_TAIL_VALUES = frozenset("-c -n --bytes --lines".split())
_SORT_FLAGS = frozenset(
    "-b -c -C -d -f -g -h -i -M -n -r -s -u -V -z --check --dictionary-order "
    "--general-numeric-sort --human-numeric-sort --ignore-case --ignore-leading-blanks "
    "--ignore-nonprinting --month-sort --numeric-sort --reverse --stable --unique --version-sort "
    "--zero-terminated".split()
)
_SORT_VALUES = frozenset("-k -t --field-separator --key --sort".split())
_UNIQ_FLAGS = frozenset("-c -d -i -u -z --count --repeated --ignore-case --unique --zero-terminated".split())
_UNIQ_VALUES = frozenset("-f -s -w --skip-fields --skip-chars --check-chars".split())
_DATE_FLAGS = frozenset("-R -u --rfc-email --utc --universal".split())
_DATE_VALUES = frozenset("-d -r --date --reference".split())
_HOSTNAME_FLAGS = frozenset("-a -A -d -f -i -I -s -y --alias --domain --fqdn --ip-address --short".split())
_PGREP_FLAGS = frozenset("-a -c -f -i -l -n -o -v -x".split())
_PGREP_VALUES = frozenset("-u -U -g -G -P -s -t".split())


def _command_is_readonly(words: list[str]) -> bool:
    args = _unwrap(words)
    if not args:
        return False
    cmd = args.popleft()
    if cmd in _SIMPLE_COMMANDS:
        return True
    if cmd == "git":
        return _git_is_readonly(args)
    if cmd == "systemctl":
        _, operands = _parse_options(args, _SYSTEMCTL_FLAGS, _SYSTEMCTL_VALUES)
        return bool(operands) and operands[0] in _SYSTEMCTL_SUBCOMMANDS
    if cmd == "journalctl":
        _parse_options(args, _JOURNAL_FLAGS, _JOURNAL_VALUES)
        return True
    if cmd == "redis-cli":
        _, operands = _parse_options(args, _REDIS_FLAGS, _REDIS_VALUES, stop_at_operand=True)
        return bool(operands) and operands[0].lower() in _REDIS_SUBCOMMANDS
    if cmd == "psql":
        return _psql_is_readonly(args)
    if cmd == "awk":
        return _awk_is_readonly(args)
    if cmd == "sed":
        return _sed_is_readonly(args)
    if cmd == "find":
        return not _FIND_WRITES.intersection(args)
    if cmd == "tail":
        # GNU tail's legacy count form is read-only only when it is purely numeric.
        if args and re.fullmatch(r"-[0-9]+", args[0]):
            args.popleft()
        _parse_options(args, _TAIL_FLAGS, _TAIL_VALUES)
        return True
    if cmd == "sort":
        _parse_options(args, _SORT_FLAGS, _SORT_VALUES)
        return True
    if cmd == "uniq":
        _, operands = _parse_options(args, _UNIQ_FLAGS, _UNIQ_VALUES)
        return len(operands) <= 1
    if cmd == "pgrep":
        _, operands = _parse_options(args, _PGREP_FLAGS, _PGREP_VALUES)
        return len(operands) <= 1
    if cmd == "date":
        _, operands = _parse_options(args, _DATE_FLAGS, _DATE_VALUES)
        return len(operands) <= 1 and all(arg.startswith("+") for arg in operands)
    if cmd == "hostname":
        _, operands = _parse_options(args, _HOSTNAME_FLAGS, ())
        return not operands
    if cmd == "printf":
        return bool(args) and (args[0] == "--" or not args[0].startswith("-"))
    return False


def is_readonly_remote_command(command: str) -> tuple[bool, str]:
    """Allow a schedule to skip escalation only if every command is recognized as read-only."""
    if not isinstance(command, str) or not command.strip():
        return False, "empty_command"
    if any(fragment in command for fragment in (*_SUBSTITUTIONS, "\0", "\r")):
        return False, "unsupported_shell_syntax"
    if _AADS_DEPLOY_REWRITE.search(command):
        return False, "remote_runner_rewrite"
    try:
        found_command = False
        for words in _segments(command):
            if not _command_is_readonly(words):
                return False, "command_not_allowlisted"
            found_command = True
    except (ValueError, IndexError, StopIteration):
        return False, "unsupported_shell_syntax"
    return (True, READONLY_REASON) if found_command else (False, "empty_command")
