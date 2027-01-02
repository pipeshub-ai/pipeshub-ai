"""Run one command confined by Landlock, then exec it.

    python -I -S landlock_exec.py <readable-dir>... -- <argv...>
    python -I -S landlock_exec.py --view=<fd> [--build] [--unconfined] -- <argv...>

The second form runs the command in a view (``view_files``): a directory that
shows chosen files of other directories, each of which it may read by itself.

The command, and everything it starts, may read the <readable-dir>s and the system's
programs and libraries, write only /dev/null, and use no network (on kernels
with Landlock ABI 4 or later). Each stage also gets at most 30 s of CPU and
2 GiB of memory. The storage
tools run every pipeline stage this way, so a command that slips past their
validator still cannot read another tenant's files, the app's configuration or
/proc, or write anything. Exits 126 without running the command when Landlock
cannot be applied.

Standard library only, and kept to what -I -S provides: it runs once per stage.
"""

import ctypes
import os
import resource
import stat
import sys
import warnings  # noqa: F401 - os.execvp imports it lazily, after the interpreter's own files may be unreadable

_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446  # same on every arch
_CREATE_RULESET_VERSION = 1
_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_REFER, _TRUNCATE, _IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
_NET_BIND_TCP, _NET_CONNECT_TCP = 1 << 0, 1 << 1

# The storage tools kill a command at 30 s of wall time; a stage gets no more CPU,
# and a pathological pattern cannot take the memory the service shares with it.
CPU_SECONDS = 30
MEMORY_BYTES = 2 << 30

SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
_FILE_RIGHTS = EXECUTE | WRITE_FILE | READ_FILE | _TRUNCATE | _IOCTL_DEV


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64)]


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


# openat2(2), same number on every arch.
_OPENAT2 = 437
_RESOLVE_NO_SYMLINKS, _RESOLVE_BENEATH = 0x04, 0x08
# The files of a view are open under the numbers from here on, in the order of its list.
FIRST_FILE_FD = 32
# What a command may open beside them.
_SPARE_FDS = 256


class _OpenHow(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def abi_version() -> int:
    """The kernel's Landlock ABI version, or 0 when Landlock is unavailable."""
    try:
        version = _libc().syscall(_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(_CREATE_RULESET_VERSION))
    except OSError:
        return 0
    return max(int(version), 0)


def confine(*readable_dirs, readable_fds=()) -> None:  # noqa: ANN001, ANN002
    """Restrict this process (and what it execs) as described above; raises OSError.

    *readable_fds* gives open files that stay readable, each by itself. Such a
    rule is on the file, not on its path: another file put in its place is refused.
    """
    libc = _libc()
    abi = abi_version()
    if abi < 1:
        raise OSError("Landlock is not available on this kernel")
    handled = (1 << 13) - 1
    if abi >= 2:
        handled |= _REFER
    if abi >= 3:
        handled |= _TRUNCATE
    if abi >= 5:
        handled |= _IOCTL_DEV
    attr = _RulesetAttr(handled, (_NET_BIND_TCP | _NET_CONNECT_TCP) if abi >= 4 else 0)
    size = ctypes.sizeof(_RulesetAttr) if abi >= 4 else ctypes.sizeof(ctypes.c_uint64)
    ruleset = libc.syscall(_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0))
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset failed")
    try:
        rules = [(d, READ_FILE | READ_DIR) for d in readable_dirs]
        rules += [(d, READ_FILE | READ_DIR | EXECUTE) for d in SYSTEM_DIRS]
        rules.append(("/dev/null", READ_FILE | WRITE_FILE))
        for path, wanted in rules:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            try:
                allowed = wanted if os.path.isdir(path) else wanted & _FILE_RIGHTS
                rule = _PathBeneathAttr(allowed & handled, fd)
                if libc.syscall(_ADD_RULE, ctypes.c_int(ruleset), ctypes.c_int(_RULE_PATH_BENEATH),
                                ctypes.byref(rule), ctypes.c_uint32(0)) < 0:
                    raise OSError(ctypes.get_errno(), f"landlock_add_rule failed for {path}")
            finally:
                os.close(fd)
        rule = _PathBeneathAttr(READ_FILE, 0)
        args = (ctypes.c_int(ruleset), ctypes.c_int(_RULE_PATH_BENEATH), ctypes.byref(rule), ctypes.c_uint32(0))
        for rule.parent_fd in readable_fds:
            if libc.syscall(_ADD_RULE, *args) < 0:
                raise OSError(ctypes.get_errno(), "landlock_add_rule failed for a file of the view")
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(NO_NEW_PRIVS) failed")
        if libc.syscall(_RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0)) < 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self failed")
    finally:
        os.close(ruleset)


def limit_resources() -> None:
    """Cap this process's (and what it execs') CPU time and address space."""
    for which, wanted in ((resource.RLIMIT_CPU, CPU_SECONDS), (resource.RLIMIT_AS, MEMORY_BYTES)):
        _soft, hard = resource.getrlimit(which)
        cap = wanted if hard == resource.RLIM_INFINITY else min(wanted, hard)
        resource.setrlimit(which, (cap, cap))


def _open_below(libc, folder: int, folder_real: bytes, rel: bytes, *, openat2: bool) -> int:  # noqa: ANN001
    """The regular file *rel* below the open directory *folder* (really at
    *folder_real*), opened O_PATH; -1 when it is gone or has a link in its path."""
    how = _OpenHow(getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW | os.O_CLOEXEC, 0, _RESOLVE_NO_SYMLINKS | _RESOLVE_BENEATH)
    fd = -1
    if openat2:
        fd = libc.syscall(_OPENAT2, ctypes.c_int(folder), ctypes.c_char_p(rel), ctypes.byref(how),
                          ctypes.c_size_t(ctypes.sizeof(how)))
        if fd < 0:
            return -1
    else:
        path = os.path.join(folder_real, rel)
        try:
            fd = os.open(path, how.flags)
            real = os.readlink(b"/proc/self/fd/%d" % fd) if os.path.isdir("/proc/self/fd") else os.path.realpath(path)
        except OSError:
            real = None
        if real != path:
            if fd >= 0:
                os.close(fd)
            return -1
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return fd
    os.close(fd)
    return -1


def _has_openat2(libc) -> bool:  # noqa: ANN001
    """Whether the kernel has openat2 and no seccomp filter refuses it."""
    if sys.platform != "linux":
        return False
    how = _OpenHow(os.O_PATH | os.O_CLOEXEC, 0, _RESOLVE_NO_SYMLINKS)
    fd = libc.syscall(_OPENAT2, ctypes.c_int(-100), ctypes.c_char_p(b"/"), ctypes.byref(how),
                      ctypes.c_size_t(ctypes.sizeof(how)))
    if fd >= 0:
        os.close(fd)
    return fd >= 0


def _can_hold(files: int) -> bool:
    """Whether this process may keep *files* open; raises its own limit when it must."""
    needed = FIRST_FILE_FD + files + _SPARE_FDS
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY or soft >= needed:
        return True
    if hard != resource.RLIM_INFINITY and hard < needed:
        return False
    resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))
    return True


def read_list(list_fd: int):  # noqa: ANN201
    """The view that the open file *list_fd* describes, as (directory, groups); closes it.

    Fields ended by NUL: the view's directory; then for every directory the
    files come from, its path, the number of files, and for each file its name
    in the view and its path below that directory.
    """
    with open(list_fd, "rb") as listed:
        listed.seek(0)
        fields = listed.read().split(b"\0")
    groups, at = [], 1
    while at < len(fields) - 1:
        end = at + 2 + 2 * int(fields[at + 1])
        groups.append((fields[at], fields[at + 2:end:2], fields[at + 3:end:2]))
        at = end
    return fields[0], groups


def view_files(groups, *, build: bool):  # noqa: ANN001, ANN201
    """Open each file of the view in the current directory and yield it, to be
    made readable; with *build* also put its entry into the view.

    An entry is a symbolic link to ``/proc/self/fd/<n>``: a file this process
    opened and the command inherits. So a stored file never gets a second name
    (the storage service refuses to serve a file that has one), the link does
    not say where the file is stored, a file replaced meanwhile is read as it
    was, and a view left behind leads nowhere. Without /proc, or where so many
    files may not be open at once, the link names the stored file instead;
    what may be read is the same.
    """
    libc = _libc()
    openat2 = _has_openat2(libc)
    hold = os.path.isdir("/proc/self/fd") and _can_hold(sum(len(names) for _folder, names, _rels in groups))
    number, made = FIRST_FILE_FD - 1, set()
    for folder, names, rels in groups:
        real = os.path.realpath(folder)
        try:
            folder_fd = os.open(real, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:  # the connector's records were removed meanwhile
            folder_fd = -1
        for name, rel in zip(names, rels):
            number += 1
            fd = _open_below(libc, folder_fd, real, rel, openat2=openat2) if folder_fd >= 0 else -1
            if fd < 0:
                if not build:
                    # Gone since the first command made the entry, so the entry goes too: a link that leads
                    # nowhere would fail a search, and an empty file would count as one without the text.
                    try:  # noqa: SIM105 - one import less for every command
                        os.unlink(name)
                    except FileNotFoundError:
                        pass
                continue
            if build:
                parent = os.path.dirname(name)
                if parent not in made:
                    os.makedirs(parent, exist_ok=True)
                    made.add(parent)
                os.symlink(b"/proc/self/fd/%d" % number if hold else os.path.join(real, rel), name)
            if hold:
                os.dup2(fd, number)
            yield fd
            os.close(fd)
        if folder_fd >= 0:
            os.close(folder_fd)


def _enter_view(options) -> None:  # noqa: ANN001
    """Make (``--build``) and go into the view of ``--view=<fd>``, able to read nothing else."""
    view_dir, groups = read_list(int(options[0].partition("=")[2]))
    build = "--build" in options
    if build:
        os.makedirs(view_dir)
    os.chdir(view_dir)
    files = view_files(groups, build=build)
    if "--unconfined" in options:
        for _fd in files:
            pass
    else:
        limit_resources()
        confine(view_dir, readable_fds=files)


def main(argv: list[str]) -> None:
    sep = argv.index("--") if "--" in argv else 0
    if sep < 2 or sep + 1 >= len(argv):
        sys.stderr.write("usage: landlock_exec.py (--view=<fd> [--build] [--unconfined] | <readable-dir>...) -- <argv...>\n")
        sys.exit(2)
    try:
        if argv[1].startswith("--view="):
            _enter_view(argv[1:sep])
        else:
            limit_resources()
            confine(*argv[1:sep])
    except (OSError, ValueError, MemoryError) as e:
        # Of a view only the reason is told: the error can name a stored path.
        said = f"cannot use the record view: {getattr(e, 'strerror', None) or type(e).__name__}" if argv[1].startswith("--view=") else e
        sys.stderr.write(f"landlock: refusing to run unconfined: {said}\n")
        sys.exit(126)
    os.execvp(argv[sep + 1], argv[sep + 1:])


if __name__ == "__main__":
    main(sys.argv)
