"""Real Math service peer for Terminan tests (no Math mocks).

Terminan's package never imports Math; it calls the versioned Math service
over HTTP (terminan.math_client). Tests that exercise those calls start the
real Math service from the installed Math distribution in a separate process
on a random loopback port, once per test process, and point
TERMINAN_MATH_URL/TOKEN at it. The test process itself never imports Math.
TERMINAN_TEST_MATH_PYTHON names the interpreter of a separate Math
environment (Math needs CPython 3.13); by default this interpreter is used.

Without an installed Math distribution the dependent tests are skipped,
unless TERMINAN_REQUIRE_MATH_SERVICE=1 (CI), where that is a failure.
"""
import atexit
import importlib.util
import os
import secrets
import subprocess
import sys
import unittest

_PEER = None
_SERVE = (
    "import sys, math_service\n"
    "server = math_service.make_server(sys.stdin.readline().strip(), '127.0.0.1', 0)\n"
    "print(server.server_address[1], flush=True)\n"
    "server.serve_forever()\n"
)


def ensure():
    global _PEER
    if _PEER is not None:
        return _PEER
    python = os.environ.get("TERMINAN_TEST_MATH_PYTHON") or sys.executable
    if python == sys.executable and importlib.util.find_spec("math_service") is None:
        if os.environ.get("TERMINAN_REQUIRE_MATH_SERVICE") == "1":
            raise RuntimeError("Math service distribution required but not installed")
        raise unittest.SkipTest("Math service distribution not installed")
    token = secrets.token_hex(24)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("TERMINAN_", "MATH_SERVICE_"))}
    process = subprocess.Popen([python, "-c", _SERVE], env=env, text=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    process.stdin.write(token + "\n")
    process.stdin.close()
    line = process.stdout.readline().strip()
    if not line.isdigit():
        process.kill()
        raise RuntimeError("Math service peer did not start")
    os.environ["TERMINAN_MATH_URL"] = "http://127.0.0.1:" + line
    os.environ["TERMINAN_MATH_TOKEN"] = token

    def stop():
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
    atexit.register(stop)
    _PEER = process
    return process
