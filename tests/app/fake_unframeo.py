#!/usr/bin/env python3
"""A stand-in for the unframeo binary.

It parses argv the way unframeo's flag package does (flags first, then the
command), logs what it was called with, and replays a scripted response.

FAKE_UNFRAMEO_SCENARIO points at a JSON file mapping a command name (or
"default") to a response: {stdout_before, stdout, stderr, stdout_hex,
stderr_hex, exit, sleep, write_config, write_files}. write_files maps file
names to hex content, created in the -out directory; "OUT" in stdout is
replaced by that directory. stdout_before is printed and flushed
before the sleep, like a line unframeo prints while it waits. FAKE_UNFRAMEO_LOG points at a file that gets one JSON line per
call: argv, command, args, pid, and the mtime of each send source.
"""

import json
import os
from pathlib import Path
import sys
import time

VALUE_FLAGS = {
    "-config",
    "-net",
    "-discover",
    "-timeout",
    "-frame",
    "-caption",
    "-id",
    "-taken",
    "-size",
    "-out",
    "-wait",
}
BOOL_FLAGS = {"-fit", "-v", "-single-segment", "-json"}


def main() -> int:
    argv = sys.argv[1:]
    flags: dict[str, str | bool] = {}
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in VALUE_FLAGS:
            flags[argv[i]] = argv[i + 1]
            i += 2
        elif argv[i] in BOOL_FLAGS:
            flags[argv[i]] = True
            i += 1
        else:
            sys.stderr.write(f"unframeo: unexpected flag {argv[i]}\n")
            return 2
    command, args = (argv[i], argv[i + 1 :]) if i < len(argv) else ("", [])

    scenario = json.loads(Path(os.environ["FAKE_UNFRAMEO_SCENARIO"]).read_text())
    response = scenario.get(command, scenario.get("default", {}))

    record = {
        "argv": argv,
        "flags": flags,
        "command": command,
        "args": args,
        "pid": os.getpid(),
    }
    if command == "send":
        record["mtimes"] = {a: os.stat(a).st_mtime for a in args if os.path.exists(a)}
        record["sizes"] = {a: os.stat(a).st_size for a in args if os.path.exists(a)}
    with open(os.environ["FAKE_UNFRAMEO_LOG"], "a") as log:
        log.write(json.dumps(record) + "\n")

    if response.get("stdout_before"):
        sys.stdout.write(response["stdout_before"])
        sys.stdout.flush()
    if response.get("sleep"):
        time.sleep(response["sleep"])
    if "write_config" in response and "-config" in flags:
        path = Path(str(flags["-config"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(response["write_config"]))
    out_dir = str(flags.get("-out", ""))
    for name, content in response.get("write_files", {}).items():
        Path(out_dir, name).write_bytes(bytes.fromhex(content))
    if "stdout_hex" in response:
        sys.stdout.buffer.write(bytes.fromhex(response["stdout_hex"]))
    sys.stdout.write(response.get("stdout", "").replace("OUT", out_dir))
    sys.stderr.write(response.get("stderr", ""))
    sys.stderr.flush()
    if "stderr_hex" in response:
        sys.stderr.buffer.write(bytes.fromhex(response["stderr_hex"]))
    return int(response.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
