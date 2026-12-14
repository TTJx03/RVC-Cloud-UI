"""Parse pasted SSH login commands (e.g. from AutoDL) into form fields.

Handles the shapes users actually paste::

    ssh -p 12345 root@connect.nmb1.seetacloud.com
    ssh root@1.2.3.4 -p 2222
    ssh -i ~/.ssh/id_rsa -o StrictHostKeyChecking=no user@host
    ssh -l root -p22 host.example.com
    ssh://root@host:2222
"""

from __future__ import annotations

import re
import shlex
from typing import Dict, Optional
from urllib.parse import urlparse

# ssh options that consume the following token as their value.
_OPTIONS_WITH_VALUE = {
    "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-J", "-L", "-l", "-m",
    "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w", "-i",
}


def _split(command: str) -> list:
    command = command.strip().strip("`")
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def parse_ssh_command(command: str) -> Dict[str, Optional[object]]:
    """Parse an ssh command into {host, port, user, key_path}.

    Missing pieces come back as ``None`` (port defaults to ``None`` so
    the caller can keep its current value).  Raises ``ValueError`` when
    no host can be found at all.
    """
    if not command or not command.strip():
        raise ValueError("登录指令为空")
    text = command.strip()

    # ssh://user@host:port form
    if text.lower().startswith("ssh://"):
        parsed = urlparse(text)
        if not parsed.hostname:
            raise ValueError("无法从指令中识别主机")
        return {
            "host": parsed.hostname,
            "port": parsed.port,
            "user": parsed.username,
            "key_path": None,
        }

    tokens = _split(text)
    if tokens and tokens[0].lower() in ("ssh", "ssh.exe"):
        tokens = tokens[1:]

    host: Optional[str] = None
    user: Optional[str] = None
    port: Optional[int] = None
    key_path: Optional[str] = None

    i = 0
    while i < len(tokens):
        token = tokens[i]
        # Combined short option with attached value: -p2222, -iroot.pem
        match = re.fullmatch(r"(-[a-zA-Z])(.+)", token)
        if match and match.group(1) in _OPTIONS_WITH_VALUE and not token.startswith("--"):
            option, value = match.group(1), match.group(2)
            i += 1
        elif token in _OPTIONS_WITH_VALUE:
            option = token
            value = tokens[i + 1] if i + 1 < len(tokens) else ""
            i += 2
        elif token.startswith("-") and token != "-":
            i += 1  # flag without a value we care about (-v, -N, -T…)
            continue
        else:
            # Positional argument: [user@]host — first one wins; anything
            # after it is a remote command and is ignored.
            if host is None:
                if "@" in token:
                    maybe_user, maybe_host = token.rsplit("@", 1)
                    user = user or maybe_user or None
                    host = maybe_host
                else:
                    host = token
            i += 1
            continue

        if option == "-p":
            try:
                port = int(value)
            except ValueError:
                raise ValueError(f"端口不合法: {value}")
        elif option == "-i":
            key_path = value.strip("\"'")
        elif option == "-l":
            user = value
        # Other options (-o, -J, -L…) are consumed and ignored.

    if not host:
        raise ValueError("无法从指令中识别主机, 请确认粘贴的是完整的 ssh 登录指令")
    # Strip a trailing :port some panels append to the host.
    if ":" in host and host.count(":") == 1:
        maybe_host, maybe_port = host.rsplit(":", 1)
        if maybe_port.isdigit() and port is None:
            host, port = maybe_host, int(maybe_port)
    return {"host": host, "port": port, "user": user, "key_path": key_path}
