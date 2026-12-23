"""Run one installed child with bounded rotating stdout/stderr logs.

No shell, service adoption or data removal. The cluster launcher (a Windows
Scheduled Task per role, or ``nohup`` on Linux) supplies the exact interpreter,
working directory and role arguments.

``--restart`` keeps the child running: after it exits for any reason other than
a stop request it is started again with a growing delay (5 s doubling to 60 s,
back to 5 s after ten minutes of healthy running).

Polite stop: creating ``<log>.stop`` (or SIGTERM on POSIX) asks the child to
finish (Ctrl+C on Windows, SIGTERM on POSIX), waits ``--grace`` seconds, and only
then kills it. A stale stop file is removed when the runner starts.
"""
import argparse
import codecs
import errno
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

ENV_LINE = re.compile(r"([A-Z_][A-Z0-9_]*)=(.*)")
RESTART_MIN, RESTART_MAX, HEALTHY_SECONDS = 5.0, 60.0, 600.0


def claim_service(lock):
    """Keep repeated starts for this checkout and role from spawning another child."""
    try:
        if sys.platform == "win32":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise
        return False
    return True


def child_environment(env_files, assignments, base=None):
    """The process environment plus ``NAME=value`` lines of each existing env file, then ``--set``."""
    env = dict(os.environ if base is None else base)
    for name in env_files:
        try:
            text = Path(name).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        for line in text.splitlines():
            match = ENV_LINE.fullmatch(line.rstrip("\r"))
            if match:
                env[match[1]] = match[2]
    for item in assignments:
        match = ENV_LINE.fullmatch(item)
        if not match:
            raise ValueError(f"--set needs NAME=value, got {item!r}")
        env[match[1]] = match[2]
    return env


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log',required=True)
    parser.add_argument('--env-file',action='append',default=[],help='NAME=value file loaded if it exists')
    parser.add_argument('--set',action='append',default=[],metavar='NAME=VALUE',help='extra environment value')
    parser.add_argument('--restart',action='store_true',help='start the child again after it exits')
    parser.add_argument('--grace',type=float,default=30.0,help='seconds a stopping child gets before it is killed')
    parser.add_argument('command',nargs=argparse.REMAINDER)
    args=parser.parse_args(argv);command=args.command
    if command[:1]==['--']:command=command[1:]
    if not command:parser.error('child command required')
    try:
        env=child_environment(args.env_file,args.set)
    except ValueError as exc:
        parser.error(str(exc))
    path=Path(args.log);path.parent.mkdir(parents=True,exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        if not claim_service(lock):
            return 0
        stop_file=path.with_name(path.name+'.stop')
        stop_file.unlink(missing_ok=True)
        return run_child(path, command, env=env, restart=args.restart, grace=args.grace, stop_file=stop_file)


def polite_stop(child):
    """Ask the child to finish: Ctrl+C on Windows (same console), SIGTERM on POSIX."""
    try:
        if sys.platform == "win32":
            # The child shares this runner's console and process group; the runner
            # ignores Ctrl+C itself (see run_child), so only the service stops.
            os.kill(0, signal.CTRL_C_EVENT)
        else:
            child.send_signal(signal.SIGTERM)
    except OSError:
        child.terminate()


def run_child(path, command, env=None, restart=False, grace=30.0, stop_file=None):
    handlers=[RotatingFileHandler(str(path)+suffix,maxBytes=10*1024**2,backupCount=3,encoding='utf-8') for suffix in ('','.err')]
    for handler in handlers:handler.terminator=''
    stopping=threading.Event();guard=threading.RLock();state={'child':None,'asked':set()}
    def drain(pipe,handler):
        decoder=codecs.getincrementaldecoder('utf-8')(errors='replace')
        try:
            while True:
                chunk=pipe.read1(4096)
                if not chunk:break
                handler.handle(logging.LogRecord('child',logging.INFO,'',0,decoder.decode(chunk),(),None))
            tail=decoder.decode(b'',final=True)
            if tail:handler.handle(logging.LogRecord('child',logging.INFO,'',0,tail,(),None))
        finally:pipe.close()
    def note(text):
        stamp=time.strftime('%Y-%m-%d %H:%M:%S')
        handlers[1].handle(logging.LogRecord('runner',logging.INFO,'',0,f'[run_service {stamp}] {text}\n',(),None))
    def stop_child(child):
        """Polite stop once per child, then a kill after the grace period."""
        with guard:
            if child is None or child.pid in state['asked'] or child.poll() is not None:return
            state['asked'].add(child.pid)
        note('stop requested: asking the service to finish')
        polite_stop(child)
        def enforce():
            try:child.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                note(f'service still running after {grace:g}s: killing it');child.kill()
        threading.Thread(target=enforce,daemon=True).start()
    def request_stop(*_):
        with guard:
            stopping.set();child=state['child']
        stop_child(child)
    def watch():
        while not stopping.is_set():
            if stop_file is not None and stop_file.exists():
                request_stop();return
            stopping.wait(1.0)
    previous={}
    if sys.platform=='win32':
        # Ctrl+C is how this runner stops its child politely; it must not stop the runner.
        previous[signal.SIGINT]=signal.signal(signal.SIGINT,signal.SIG_IGN)
    elif threading.current_thread() is threading.main_thread():
        previous[signal.SIGTERM]=signal.signal(signal.SIGTERM,request_stop)
    threading.Thread(target=watch,daemon=True).start()
    delay=RESTART_MIN
    try:
        while True:
            threads=[];started=time.monotonic()
            with guard:
                if stopping.is_set():
                    note('stop requested before the service started');return 0
                # No CREATE_NO_WINDOW / new process group on Windows: the child shares the
                # runner's hidden console so Ctrl+C reaches it for a polite stop.
                child=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                       close_fds=True,env=env)
                state['child']=child
            if stopping.is_set():stop_child(child)   # a stop that arrived while it was starting
            for pipe,handler in zip((child.stdout,child.stderr),handlers):
                thread=threading.Thread(target=drain,args=(pipe,handler));thread.start();threads.append(thread)
            code=child.wait()
            for thread in threads:thread.join(timeout=10)
            if stopping.is_set():
                note(f'service stopped (exit {code})');return 0
            if not restart:return code
            if time.monotonic()-started>=HEALTHY_SECONDS:delay=RESTART_MIN
            note(f'service exited with {code}: starting it again in {delay:g}s')
            if stopping.wait(delay):
                note('stop requested while waiting to restart');return 0
            delay=min(RESTART_MAX,delay*2)
    except KeyboardInterrupt:
        child=state['child']
        if child:child.terminate();child.wait(timeout=10)
        return 130
    finally:
        stopping.set()
        for signum,handler in previous.items():signal.signal(signum,handler)
        for handler in handlers:handler.close()

if __name__=='__main__':raise SystemExit(main())
