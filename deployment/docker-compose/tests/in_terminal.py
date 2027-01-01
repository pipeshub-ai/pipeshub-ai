"""Runs a command on a terminal of its own, types this program's input there and prints what the terminal showed.

Used by the shell tests: ``printf 'y\\n' | python3 in_terminal.py bash script.sh``. Not script(1), whose options differ
between Linux and macOS, and whose BSD version sends the end of the input before the input.
"""

import os
import pty
import sys

typed = sys.stdin.buffer.read()
pid, terminal = pty.fork()
if pid == 0:
    os.execvp(sys.argv[1], sys.argv[1:])
os.write(terminal, typed)
while True:
    try:
        shown = os.read(terminal, 4096)
    except OSError:  # how Linux reports that the program has closed the terminal
        break
    if not shown:
        break
    sys.stdout.buffer.write(shown)
sys.stdout.flush()
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
