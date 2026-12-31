"""Keep live compatibility runtime objects outside Ren'Py saves."""

import renpy


class SessionDict(object):
    """Dictionary proxy backed by process-local data.

    A save stores only the lookup key. Restoring the proxy reconnects it to
    the live state when that state is still available in the process.
    """

    _DATA = {}

    def __init__(self, key="krkr_state"):
        self.key = key
        SessionDict._DATA.setdefault(key, {})

    @property
    def _d(self):
        return SessionDict._DATA.setdefault(self.key, {})

    def __getstate__(self):
        return {"key": self.key}

    def __setstate__(self, d):
        self.key = d.get("key", "krkr_state") if isinstance(d, dict) else "krkr_state"
        SessionDict._DATA.setdefault(self.key, {})

    def __getitem__(self, k):
        return self._d[k]

    def __setitem__(self, k, v):
        self._d[k] = v

    def __delitem__(self, k):
        del self._d[k]

    def __contains__(self, k):
        return k in self._d

    def __len__(self):
        return len(self._d)

    def __iter__(self):
        return iter(self._d)

    def get(self, k, default=None):
        return self._d.get(k, default)

    def setdefault(self, k, default=None):
        return self._d.setdefault(k, default)

    def clear(self):
        self._d.clear()


