"""비밀 경로의 쓰기 대상 판정과 값 없는 작업 요청 형식."""
from __future__ import annotations

import re
import shlex
from typing import Any

from app.core.project_config import PROJECT_MAP
from app.services import server_registry
from scripts.run_secret_op import EXAMPLE_SUFFIXES, Operation, Rejected, parse_args

USAGE = (
    "run_remote_command: run_secret_op --commit <40자리 SHA> "
    "--script scripts/secret_ops/<이름>.sh --sha256 <64자리> "
    "--path <절대경로> ... --item <이름> ... [--host <별칭> ...]"
)

# 파일명 단위로 판정한다. 셸 인용부·변수 대입·스크립트 내부도 원문에서 찾는다.
_SECRET_PATH = re.compile(
    r"(?<![\w.-])(?:/root/\.secrets|\.ssh|\.env(?:\.[\w.-]+)?|"
    r"id_(?:rsa|ed25519|ecdsa)(?:\.pub)?|\.aws/credentials|\.netrc|"
    r"credentials\.json|[\w.-]+\.(?:p12|jks|keystore))(?![\w.-])",
    re.IGNORECASE,
)
_SECRET_FILE_TOOLS = {"Write", "Edit", "write_remote_file", "patch_remote_file"}


def is_secret_path(text: str) -> bool:
    for match in _SECRET_PATH.finditer(text.replace("\\", "/")):
        name = match[0].lower()
        if name.startswith(".env.") and name.endswith(EXAMPLE_SUFFIXES):
            continue
        return True
    return False


_COMMAND_TOOLS = {"run_remote_command", "Bash", "execute_sandbox", "pc_execute", "device_command"}
_MUTATORS = {"tee", "rm", "touch", "truncate", "chmod", "chown", "mkdir", "unlink", "rmdir"}
_COPY = {"cp", "install", "scp", "rsync", "ln"}
_KEY_CHANGES = {
    "-genkeypair", "-genkey", "-genseckey", "-importkeystore", "-importcert", "-import",
    "-importpass", "-changealias", "-delete", "-keypasswd", "-storepasswd", "-keyclone",
    "-selfcert",
}
_ASSIGN = re.compile(r"[A-Za-z_]\w*=")
_INLINE_WRITE = re.compile(
    r"""\bopen\s*\([^)]*,\s*(?:mode\s*=\s*)?['"][rwbta+x]*[wax+][rwbta+x]*['"]"""
    r"|\b(?:write|writelines|write_text|write_bytes|writeFileSync|writeFile|appendFile|"
    r"remove|unlink|rename|replace|copyfile|move|touch|chmod|chown|mkdir|truncate)\s*\("
    r"|\bO_(?:WRONLY|RDWR|CREAT|APPEND|TRUNC)\b"
)
# Only for opaque code, incomplete shell syntax and here-documents.
_UNCERTAIN_WRITE = re.compile(
    r">|\b(?:tee|rm|touch|truncate|chmod|chown|mkdir|mv|cp|install|scp|rsync|ln|unlink|rmdir)\b"
    r"|\bsed\b[^;\n]*\s-(?:\w*i|-in-place)|\bdd\b[^;\n]*\bof="
    r"|\bopenssl\b[^;\n]*\s-(?:key)?out\b|\bgit\s+(?:add|commit)\b"
    r"|\bkeytool\b[^;\n]*\s-(?:gen|import|delete|change|keypasswd|storepasswd)"
)
_PUNCTUATION = ";&|<>()\n`"
_REDIRECT = re.compile(r"&?>>?\|?|>&|<>|<|<&")
_QUOTED_OPERATOR = re.compile(r"""(?<!\S)(['"])([;&|<>()]+)\1(?=\s|$)""")
_RESERVED = re.compile(r"^\s*run_secret_op\b")
_OP_SCRIPT = re.compile(r"(?:^|/)scripts/secret_ops/[^/]+\.sh$")
_SSH_OPTIONS = {"-" + c for c in "BbcDEeFIiJLlmOopQRSWw"}
_IDENTITY = re.compile(r"(?:-o)?IdentityFile=(.+)", re.IGNORECASE)
_INPUT_PATH = re.compile(r"[\w./~: +\${}-]+")
_RUNTIME_ENV_REF = re.compile(r"\$\{?AADS_RUNTIME_ENV_FILE\b")
_RUNTIME_ENV_NAME = re.compile(r"\bAADS_RUNTIME_ENV_FILE\b(?!=)")


def _uncertain_write(text: str) -> bool:
    text = re.sub(r"\d*>(?:&\d+|\s*/dev/null)\b", "", text)
    return bool(_INLINE_WRITE.search(text) or _UNCERTAIN_WRITE.search(text))


def _opaque_code_writes(code: str, has_secret: bool, runtime_file: bool) -> bool:
    references_runtime_file = runtime_file and bool(_RUNTIME_ENV_NAME.search(code))
    return (has_secret or references_runtime_file) and _uncertain_write(code)


def _skip_options(args: list[str], with_value: set[str]) -> list[str]:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        option = args[index]
        index += 1
        if option == "--":
            break
        if option in with_value:
            index += 1
    return args[index:]


def _unwrap(words: list[str]) -> list[str] | None:
    command = words[0].rsplit("/", 1)[-1]
    args = words[1:]
    if command in {"env", "sudo", "command", "exec", "nohup", "builtin", "time", "xargs"}:
        return _skip_options(args, {"-u", "-g", "-h", "-C", "-n" if command == "xargs" else "-T"})
    if command == "timeout":
        return _skip_options(args, {"-k", "-s", "--kill-after", "--signal"})[1:]
    if command in {"then", "do", "else", "if", "while", "!", "{"}:
        return args
    return None


def _option_inputs(command: str, args: list[str]) -> set[int]:
    """Return positions of literal input values in this command's option list."""
    inputs = set()
    if command == "docker":
        if not args or args[0] not in {"run", "compose", "create"}:
            return inputs
        index = 1
        file_option = "--env-file"
        attached = "--env-file="
        takes_value = {"--name", "--user", "-u", "--volume", "-v", "--network", "-e", "--env", "-f", "-p", "--project-name"}
    elif command in {"ssh", "scp", "sftp", "rsync"}:
        index = 0
        file_option = "-i"
        attached = "-i"
        takes_value = _SSH_OPTIONS
    else:
        return inputs

    while index < len(args):
        option = args[index]
        index += 1
        if option == "--" or not option.startswith("-"):
            break
        if option == file_option and index < len(args):
            if _INPUT_PATH.fullmatch(args[index]):
                inputs.add(index)
            index += 1
        elif option.startswith(attached):
            value = option.removeprefix(attached)
            if _INPUT_PATH.fullmatch(value):
                inputs.add(index - 1)
        elif option == "-e" and command == "rsync" and index < len(args):
            if _ssh_inputs_only(args[index]):
                inputs.add(index)
            index += 1
        elif command != "docker" and option.startswith("-o"):
            if option == "-o" and index < len(args):
                option = args[index]
                index += 1
            identity = _IDENTITY.fullmatch(option)
            if identity and _INPUT_PATH.fullmatch(identity[1]):
                inputs.add(index - 1)
        elif option in takes_value:
            index += 1
    return inputs


def _ssh_inputs_only(value: str) -> bool:
    """GIT_SSH_COMMAND and rsync -e contain a separate SSH argument list."""
    try:
        words = shlex.split(value)
    except ValueError:
        return False
    if not words or words[0].rsplit("/", 1)[-1] != "ssh":
        return False
    args = words[1:]
    inputs = _option_inputs("ssh", args)
    return bool(inputs) and not any(is_secret_path(word) for i, word in enumerate(args) if i not in inputs)


def _argument_has_secret(word: str) -> bool:
    if not is_secret_path(word):
        return False
    # A quoted substitution stays in one shlex word. Only inspect a complete
    # substitution, so adjoining data and additional commands stay visible.
    if word.startswith("$(") and word.endswith(")"):
        return not _ssh_inputs_only(word[2:-1])
    if word.startswith("`") and word.endswith("`"):
        return not _ssh_inputs_only(word[1:-1])
    return True


def _segment_has_secret(words: list[str], runtime_file: bool) -> bool:
    while words:
        if _ASSIGN.match(words[0]):
            name, _, value = words[0].partition("=")
            words = words[1:]
            if name == "AADS_RUNTIME_ENV_FILE" and _INPUT_PATH.fullmatch(value):
                continue
            if name == "GIT_SSH_COMMAND" and _ssh_inputs_only(value):
                continue
            # An ordinary assignment can carry the runtime path to a different variable.
            if _argument_has_secret(value) or (runtime_file and _RUNTIME_ENV_REF.search(value)):
                return True
            continue
        inner = _unwrap(words)
        if inner is None:
            args = words[1:]
            inputs = _option_inputs(words[0].rsplit("/", 1)[-1], args)
            return is_secret_path(words[0]) or any(
                _argument_has_secret(word) for i, word in enumerate(args) if i not in inputs
            )
        if any(map(is_secret_path, words[:len(words) - len(inner)])):
            return True
        words = inner
    return False


def _has_secret(tokens: list[str], runtime_file: bool) -> bool:
    # Only the input occurrence is excluded. Keep redirects, remote code and
    # other segments intact.
    words = []
    for token in tokens:
        if token and all(char in _PUNCTUATION for char in token):
            if _segment_has_secret(words, runtime_file):
                return True
            words = []
        else:
            words.append(token)
    return _segment_has_secret(words, runtime_file)


def _write_target(word: str, has_secret: bool, secret_cwd: bool, runtime_file: bool) -> bool:
    # A dynamic output may refer to a secret path assigned in another segment.
    return (is_secret_path(word) or (has_secret and ("$" in word or "`" in word))
            or (runtime_file and bool(_RUNTIME_ENV_REF.search(word)))
            or (secret_cwd and bool(word) and not word.startswith("/")))


def _segment_writes(
    words: list[str], has_secret: bool, depth: int, secret_cwd: bool, runtime_file: bool,
) -> bool:
    def target(word: str) -> bool:
        return _write_target(word, has_secret, secret_cwd, runtime_file)

    while words:
        command = words[0].rsplit("/", 1)[-1]
        args = words[1:]
        if _ASSIGN.match(words[0]):
            if words[0].startswith("GIT_SSH_COMMAND=") and _shell_writes(words[0].split("=", 1)[1], depth + 1):
                return True
            words = args
        elif (inner := _unwrap(words)) is not None:
            words = inner
        else:
            break
    if not words:
        return False
    if command == "run_secret_op" or _OP_SCRIPT.search(words[0]):
        return True
    if command == "ssh":
        remote = _skip_options(args, _SSH_OPTIONS)
        return _shell_writes(" ".join(remote[1:]), depth + 1, has_secret, runtime_file=runtime_file)
    if command in {"bash", "sh", "dash", "zsh", "ksh"}:
        for index, arg in enumerate(args[:-1]):
            if re.fullmatch(r"-\w*c\w*", arg):
                return _shell_writes(args[index + 1], depth + 1, has_secret, secret_cwd, runtime_file)
        return any(_OP_SCRIPT.search(arg) for arg in args)
    if command in _COPY or command == "mv":
        # -t sets the destination even when further source arguments follow.
        if command in {"cp", "mv", "install", "ln"}:
            for index, word in enumerate(args):
                if word in {"-t", "--target-directory"} and index + 1 < len(args):
                    if target(args[index + 1]):
                        return True
                    return command == "mv" and any(map(target, args))
                if word.startswith(("--target-directory=", "-t")):
                    return target(word.removeprefix("-t")) or (command == "mv" and any(map(target, args)))
        if command == "mv" or (command == "install" and ("-d" in args or "--directory" in args)):
            return any(map(target, args))
        operands = [word for word in args if not word.startswith("-")]
        return bool(operands and target(operands[-1]))
    if command in _MUTATORS:
        inputs = {"touch": {"-r", "--reference", "-d", "--date", "-t"},
                  "truncate": {"-r", "--reference", "-s", "--size"}}
        return any(map(target, _skip_options(args, inputs.get(command, set()))))
    if command == "sed":
        if not any(arg.startswith("--in-place") or re.fullmatch(r"-[a-zA-Z]*i.*", arg) for arg in args):
            return False
        # A pattern mentioning .env is data. Only the in-place file operands are targets.
        has_program = any(arg.startswith(("-e", "-f", "--expression", "--file")) for arg in args)
        operands = _skip_options(args, {"-e", "--expression", "-f", "--file"})
        return any(map(target, operands if has_program else operands[1:]))
    if command in {"perl", "ruby"}:
        inplace = any(re.fullmatch(r"-[0-9pnlwai]*i(?:\.[\w.-]+)?", arg) for arg in args)
        if inplace and any(map(target, _skip_options(args, {"-e", "-f"}))):
            return True
        return _opaque_code_writes(" ".join(args), has_secret, runtime_file)
    if command == "awk":
        program = _skip_options(args, {"-F", "-v"})
        return bool(program and re.search(r">\s*['\"]?[^\s;]+", program[0]) and is_secret_path(program[0]))
    if command in {"curl", "wget"}:
        short, long = ("-o", "--output") if command == "curl" else ("-O", "--output-document")
        for index, arg in enumerate(args):
            if arg in {short, long}:
                if index + 1 < len(args) and target(args[index + 1]):
                    return True
            elif arg.startswith(long + "=") and target(arg[len(long) + 1:]):
                return True
            elif arg.startswith("-") and not arg.startswith("--") and short[1] in arg[1:]:
                value = arg.split(short[1], 1)[1]
                if not value and index + 1 < len(args):
                    value = args[index + 1]
                if value != "-" and target(value):
                    return True
        return False
    if command == "tar":
        extract = False
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in {"-C", "--directory", "-f", "--file"}:
                index += 2
                continue
            if arg in {"--extract", "--get"} or (
                (arg.startswith("-") and not arg.startswith("--") or index == 0)
                and "x" in arg.lstrip("-")
            ):
                extract = True
                break
            index += 1
        if not extract:
            return False
        for index, arg in enumerate(args):
            if arg in {"-C", "--directory"} and index + 1 < len(args) and target(args[index + 1]):
                return True
            if arg.startswith("--directory=") and target(arg.partition("=")[2]):
                return True
        return False
    if command == "find":
        if "-delete" in args and any(map(target, args)):
            return True
        for index, arg in enumerate(args):
            if arg == "-exec" and any(map(target, args[:index])):
                inner = [".env" if word == "{}" else word for word in args[index + 1:] if word != "+"]
                if inner and _segment_writes(inner, True, depth + 1, secret_cwd, runtime_file):
                    return True
        return False
    if command == "ssh-keygen":
        if any(arg in {"-l", "-y", "-F"} for arg in args):
            return False
        return any(arg == "-f" and index + 1 < len(args) and target(args[index + 1])
                   for index, arg in enumerate(args))
    if command == "dd":
        return any(arg.startswith("of=") and target(arg[3:]) for arg in args)
    if command in {"openssl", "keytool"}:
        options = {"-out", "-keyout"}
        if command == "keytool":
            if not _KEY_CHANGES.intersection(arg.lower() for arg in args):
                return False
            options = {"-keystore", "-destkeystore"}
        for index, arg in enumerate(args):
            flag, _, value = arg.partition("=")
            if not value and index + 1 < len(args):
                value = args[index + 1]
            if flag.lower() in options and target(value):
                return True
        return False
    if command == "git":
        sub = _skip_options(args, {"-C", "-c", "--git-dir", "--work-tree"})
        if sub[:1] in (["add"], ["commit"], ["checkout"], ["restore"]):
            return any(map(target, _skip_options(sub[1:], {"-m", "--message", "-F", "--file", "--author"})))
        return False
    if command == "docker":
        if args[:1] == ["cp"]:
            operands = [arg for arg in args[1:] if not arg.startswith("-")]
            return bool(operands and target(operands[-1]))
        for index, word in enumerate(args):
            if word in {"-v", "--volume", "--mount"} or word.startswith(("--volume=", "--mount=")):
                mount = word.partition("=")[2] or (args[index + 1] if index + 1 < len(args) else "")
                if is_secret_path(mount) and not re.search(r"(?:[:,]ro|,readonly)(?:,|$)", mount):
                    return True
            if word in {"sh", "bash"} and _segment_writes(args[index:], has_secret, depth, False, runtime_file):
                return True
        return False
    if command in {"source", "."} and args and _OP_SCRIPT.search(args[0]):
        return True
    if command in {"eval", "source", "."} or command.startswith(("python", "perl", "ruby", "node")):
        code = " ".join(args)
        return _opaque_code_writes(code, has_secret, runtime_file)
    return False


def _strip_shell_comments(text: str) -> str:
    quote = ""
    escaped = False
    word_start = True
    result = []
    index = 0
    while index < len(text):
        char = text[index]
        if not quote and not escaped and char == "#" and word_start:
            end = text.find("\n", index)
            if end < 0:
                break
            index = end
            continue
        result.append(char)
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
            word_start = False
        elif quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
            word_start = False
        else:
            word_start = char.isspace() or char in _PUNCTUATION
        index += 1
    return "".join(result)


def _shell_writes(
    text: str, depth: int = 0, inherited: bool = False, secret_cwd: bool = False, runtime_file: bool = False,
) -> bool:
    text = _strip_shell_comments(text)
    if _RESERVED.match(text) or ("run_secret_op.py" in text and "--path" in text):
        return True
    has_secret = inherited or is_secret_path(text)
    runtime_ref = bool(_RUNTIME_ENV_NAME.search(text))
    runtime_file = runtime_file and runtime_ref
    if depth >= 8:
        return (has_secret or runtime_file) and _uncertain_write(text)
    # shlex otherwise loses the distinction between grep '>' .env and grep > .env.
    marked = _QUOTED_OPERATOR.sub(lambda match: match[1] + "\0" + match[2] + match[1], text)
    lexer = shlex.shlex(marked, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return (has_secret or runtime_file) and _uncertain_write(text)
    if not inherited and any(map(is_secret_path, tokens)):
        if runtime_ref:
            runtime_file = runtime_file or any(
                word.startswith("AADS_RUNTIME_ENV_FILE=") and is_secret_path(word) for word in tokens
            )
        has_secret = _has_secret(tokens, runtime_file)
    if "<<" in text or "`" in text or "$(" in text:
        return (has_secret or runtime_file) and _uncertain_write(text)
    if not has_secret and not runtime_file and "run_secret_op" not in text and "scripts/secret_ops/" not in text:
        return False
    words = []
    # Exclude read-only segments only when their output cannot feed a later read.
    relevant = []
    segment = []
    can_feed_read = any("|" in token for token in tokens) or bool(re.search(r"\b(?:while|read)\b", text))
    for token in tokens + [";"]:
        if token and all(char in _PUNCTUATION for char in token):
            if can_feed_read or not (segment and segment[0] in {".", "source", "stat"} and "|" not in token):
                relevant.extend(segment)
                relevant.append(token)
            segment = []
        else:
            segment.append(token)
    redirect_secret = inherited or _has_secret(relevant, runtime_file)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if _REDIRECT.fullmatch(token):
            if index == len(tokens):
                return _uncertain_write(text)
            dest = tokens[index]
            index += 1
            dup_fd = token == ">&" and (dest.isdigit() or dest == "-")
            if ">" in token and not dup_fd and _write_target(dest, redirect_secret, secret_cwd, runtime_file):
                return True
            if words and words[-1].isdigit():
                words.pop()
        elif token and all(char in _PUNCTUATION for char in token):
            if ">" in token or _segment_writes(words, has_secret, depth, secret_cwd, runtime_file):
                return True
            if words and words[0] in {"cd", "pushd"} and len(words) > 1:
                if words[-1].startswith("/"):
                    secret_cwd = is_secret_path(words[-1])
                else:
                    secret_cwd = secret_cwd or is_secret_path(words[-1])
            words = []
        else:
            words.append(token.replace("\0", ""))
    return _segment_writes(words, has_secret, depth, secret_cwd, runtime_file)


def secret_write_required(tool_name: str, tool_input: dict[str, Any]) -> bool:
    if tool_name in _SECRET_FILE_TOOLS:
        return any(is_secret_path(str(tool_input.get(key) or "")) for key in ("file_path", "path"))
    if tool_name == "git_remote_add":
        return is_secret_path(str(tool_input.get("files") or ""))
    if tool_name not in _COMMAND_TOOLS:
        return False
    for key in ("command", "cmd", "code", "params", "args"):
        value = tool_input.get(key)
        if not value:
            continue
        if key == "code" and is_secret_path(str(value)) and _uncertain_write(str(value)):
            return True
        if isinstance(value, dict):
            action = tool_input.get("command_type") or tool_input.get("command")
            if action in ("file_write", "file_upload", "file_download") and any(
                is_secret_path(str(value.get(k) or "")) for k in ("path", "file_path", "destination", "dest")
            ):
                return True
            if secret_write_required(tool_name, {k: value.get(k) for k in ("command", "code", "cmd")}):
                return True
        elif isinstance(value, list):
            if _shell_writes(shlex.join([str(v) for v in value])):
                return True
        elif _shell_writes(str(value)):
            return True
    return False


def operation(tool_name: str, tool_input: dict[str, Any]) -> Operation | None:
    if tool_name != "run_remote_command":
        return None
    if any(tool_input.get(k) for k in ("cmd", "code", "args", "params")):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str) or not re.fullmatch(r"run_secret_op(?: +[a-zA-Z0-9_./-]+)+", command):
        return None
    try:
        return parse_args(command.split()[1:])
    except (Rejected, OSError, ValueError):
        return None


def registered_hosts(op: Operation) -> bool:
    # Check the exact ledger ID before the status lookup can resolve legacy aliases.
    return all(
        host in server_registry.LEDGER_SERVER_IDS and not server_registry.is_server_decommissioning(host)
        for host in op.hosts
    )


def valid_project(project: str) -> bool:
    return project in PROJECT_MAP


def card_summary(op: Operation, project: str) -> str:
    server = PROJECT_MAP[project.upper()]["server_name"]
    return "\n".join((
        f"스크립트 {op.script}", f"커밋 {op.commit}", f"SHA-256 {op.sha256}",
        "경로 " + " ".join(op.paths), "항목 " + " ".join(op.items), "서버 " + " ".join((server, *op.hosts)),
    ))


def host_command(op: Operation) -> str:
    # Never execute even the bootstrap from an unmerged commit. Do not pipe a partial git show.
    args = ["--commit", op.commit, "--script", op.script, "--sha256", op.sha256]
    for flag, values in (("--path", op.paths), ("--item", op.items), ("--host", op.hosts)):
        for value in values:
            args.extend((flag, value))
    ancestor = shlex.join(["git", "merge-base", "--is-ancestor", op.commit, "refs/remotes/origin/main"])
    show = shlex.join(["git", "show", f"{op.commit}:scripts/run_secret_op.py"])
    return (
        f'export GIT_NO_REPLACE_OBJECTS=1; if {ancestor} 2>/dev/null && '
        f'runner=$({show} 2>/dev/null) && test -n "$runner"; then '
        f'python3 -I -c "$runner" {shlex.join(args)} 2>/dev/null; '
        'else echo REJECTED; exit 2; fi'
    )
