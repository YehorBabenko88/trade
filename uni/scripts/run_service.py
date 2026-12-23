"""Run one installed child with bounded rotating stdout/stderr logs.

No shell, arbitrary restart loop, service adoption or data removal. The cluster
launcher supplies the exact interpreter, working directory and role arguments.
"""
import argparse
import codecs
import errno
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import subprocess
import sys
import threading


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


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log',required=True)
    parser.add_argument('command',nargs=argparse.REMAINDER)
    args=parser.parse_args(argv);command=args.command
    if command[:1]==['--']:command=command[1:]
    if not command:parser.error('child command required')
    path=Path(args.log);path.parent.mkdir(parents=True,exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        if not claim_service(lock):
            return 0
        return run_child(path, command)


def run_child(path, command):
    handlers=[RotatingFileHandler(str(path)+suffix,maxBytes=10*1024**2,backupCount=3,encoding='utf-8') for suffix in ('','.err')]
    for handler in handlers:handler.terminator=''
    child=None;threads=[]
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
    try:
        child=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,close_fds=True,
                               creationflags=subprocess.CREATE_NO_WINDOW if sys.platform=='win32' else 0)
        for pipe,handler in zip((child.stdout,child.stderr),handlers):
            thread=threading.Thread(target=drain,args=(pipe,handler));thread.start();threads.append(thread)
        return child.wait()
    except KeyboardInterrupt:
        if child:child.terminate();child.wait(timeout=10)
        return 130
    finally:
        for thread in threads:thread.join(timeout=10)
        for handler in handlers:handler.close()

if __name__=='__main__':raise SystemExit(main())
