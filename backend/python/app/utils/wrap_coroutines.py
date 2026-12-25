"""One way to wrap the public coroutine methods of a class in place.

The org check, the record-group stamp and the graph write capture each wrap provider methods. They share this walk so the three agree on
which methods they see, and so the order they are applied in decides which wrapper runs first: the one applied last is the outermost.
"""
import inspect
from collections.abc import Callable, Iterable


def wrap_coroutines(
    cls: type,
    make: Callable[[Callable, str], Callable],
    *,
    mark: str,
    names: Iterable[str] | None = None,
    mro: bool = False,
    select: Callable[[str, Callable], bool] | None = None,
) -> None:
    """Replace each public coroutine method of ``cls`` with ``make(fn, name)``.

    ``names`` limits the walk; by default it is the methods ``cls`` defines itself, or, with ``mro``, also the ones it inherits (a mixin's
    methods included). A method already carrying ``mark`` is left alone: ``functools.wraps`` copies it onto every outer wrapper, so a method
    wrapped on a base class is not wrapped again on a subclass.
    """
    for name in list(names if names is not None else (dir(cls) if mro else vars(cls))):
        fn = inspect.getattr_static(cls, name, None) if mro else vars(cls).get(name)
        if name.startswith("_") or not inspect.iscoroutinefunction(fn) or getattr(fn, mark, False) or (select and not select(name, fn)):
            continue
        wrapper = make(fn, name)
        setattr(wrapper, mark, True)
        setattr(cls, name, wrapper)
