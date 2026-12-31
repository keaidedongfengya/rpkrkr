# -*- coding: utf-8 -*-
r"""KAG scenario execution loop.

Tag handlers return 0 to continue, a positive delay in milliseconds,
or a negative status. Status -1 ends execution, -2 pauses, and -3
pauses with the current tag pending. Status -4 processes events
before pausing, and -5 also preserves the current tag.
The host supplies the wait callback.
"""

__all__ = ["Conductor", "ConductorError"]


class ConductorError(Exception):
    pass


class Conductor:
    def __init__(self, parser, on_tag, on_stop=None, waiter=None):
        self.parser = parser
        self.on_tag = on_tag
        self.on_stop = on_stop
        self.waiter = waiter

        self.pending = None
        self._interrupted = False
        self.timer_enabled = False
        self.stopped = False
        self.step_count = 0
        self.max_steps = 1_000_000
        self.last_error = None
        # Keep runtime index observations separate from scheduling and saved script state.
        self.last_execution_node = None

    # Lifecycle.

    def start_process(self, immediate=False):
        self.parser.reset_interrupt()
        self._interrupted = False
        self.timer_enabled = True
        self.stopped = False
        self.step_count = 0
        self.last_execution_node = None
        if immediate:
            self.run()

    def start(self):
        self.timer_enabled = True
        self.stopped = False

    def stop(self):
        self.timer_enabled = False
        self.stopped = True

    # ---- interrupted（Conductor.tjs:237-262）----

    @property
    def interrupted(self):
        return self._interrupted

    @interrupted.setter
    def interrupted(self, value):
        self._interrupted = bool(value)
        if self._interrupted:
            self.stopped = True
        else:
            if self.timer_enabled:
                self.stopped = False

    def interrupt(self):
        self.interrupted = True

    def reset_interrupt(self):
        self.interrupted = False

    # Execution loop.

    def run(self, max_steps=None):
        """Run until the script ends, pauses, or reaches the step limit."""
        limit = max_steps if max_steps is not None else self.max_steps

        while not self.stopped and self.step_count < limit:
            self.step_count += 1

            if self._interrupted:
                break

            obj = self.pending
            self.pending = None

            if obj is None:
                try:
                    obj = self.parser.get_next_tag()
                except Exception as e:
                    self.last_error = e
                    self.stop()
                    if self.on_stop:
                        self.on_stop()
                    raise

            if obj is None:
                self.stop()
                if self.on_stop:
                    self.on_stop()
                return

            # Record the static node when available without affecting tag dispatch.
            try:
                get_node = getattr(self.parser, "get_execution_node", None)
                self.last_execution_node = (
                    get_node(getattr(self.parser, "tag_line", None))
                    if get_node is not None else None)
            except Exception:
                self.last_execution_node = None

            try:
                step = self.on_tag(obj)
            except Exception as e:
                self.last_error = e
                self.stop()
                if self.on_stop:
                    self.on_stop()
                raise

            if step is None:
                step = 0
            step = int(step)

            if step == 0:
                continue

            if step > 0:
                if self.waiter is not None:
                    self.waiter(step)
                continue

            if step == -1:
                self.stop()
                if self.on_stop:
                    self.on_stop()
                return

            if step == -2:
                break

            if step == -3:
                self.pending = obj
                break

            if step == -4:
                break

            if step == -5:
                self.pending = obj
                break

            # Treat unknown negative results as a pause.
            break

    # State transfer.

    def assign(self, other):
        self.pending = other.pending
        self._interrupted = other._interrupted
        self.timer_enabled = other.timer_enabled
        self.stopped = other.stopped
        self.step_count = other.step_count
        self.last_execution_node = other.last_execution_node

    def store_state(self):
        return {
            "pending": self.pending,
            "interrupted": self._interrupted,
            "timerEnabled": self.timer_enabled,
            "stopped": self.stopped,
        }

    def restore_state(self, state):
        if not state:
            return
        self.pending = state.get("pending")
        self._interrupted = bool(state.get("interrupted", False))
        self.timer_enabled = bool(state.get("timerEnabled", False))
        self.stopped = bool(state.get("stopped", True))
