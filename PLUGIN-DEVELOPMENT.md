# Developing rpkrkr plugins

rpkrkr 0.5 provides Python plugin API 3. A plugin can export TJS functions,
extend engine objects, register KAG tags, or intercept existing native calls.
Use the [rpkrkr SDK](https://github.com/keaidedongfengya/renpy-sdk-rpkrkr/releases)
to create a KRKRZ test project or to test with a game you have imported.

## Quick start

Save this module as `game/python-packages/rpkrkr/plugins/rpkrkr_hello.py`
in the test project. When contributing a built-in plugin, place the module
in [`rpkrkr/plugins/`](rpkrkr/plugins/) and synchronize it to the test project.

```python
from rpkrkr.plugins import PythonPlugin
from rpkrkr.plugins.tjs import TjsRuntimeError, to_int


def install(context):
    def add(this, args):
        if len(args) != 2:
            raise TjsRuntimeError("RpkrkrHelloAdd expects two arguments")
        return to_int(args[0]) + to_int(args[1])

    context.function("RpkrkrHelloAdd", add)


PLUGINS = (PythonPlugin("rpkrkr-hello.dll", install),)
```

Restart the game and run this in a TJS script. The compatibility log should
show `42`.

```tjs
Plugins.link("rpkrkr-hello.dll");
Debug.message(RpkrkrHelloAdd(20, 22));
Plugins.unlink("rpkrkr-hello.dll");
```

In a standard KAG project, the equivalent load and call look like this.

```text
[loadplugin module="rpkrkr-hello.dll"]
[eval exp="Debug.message(RpkrkrHelloAdd(20, 22))"]
```

## Discovery and loading

- Give each entry module a Python identifier as its filename stem. Entry
  modules cannot start with an underscore or end in `_ren`. A module can
  declare one or more entries in the top-level `PLUGINS` tuple or list.
- The filename and DLL link name may differ. DLL names match by basename
  without regard to case. Keep the original link name and exported names
  when replacing an existing plugin.
- Keep module imports free of side effects. The installer runs when the
  plugin is linked. Use `PythonPlugin(name, install, autoload=True)` to run
  it before the game's startup script. Imported TPM startup entries also
  resolve to registered Python implementations when a matching name exists.
  A link name ending in `.dll` or `.tpm` is an identifier for the Python
  implementation.
- Preserve the plugin's Python source and required resources in the game
  build. Load only plugins you trust, because the Python code runs inside
  the game process.

## PluginContext API

Use `context.api_version` to check the API level your plugin needs.
The [PluginContext implementation](rpkrkr/plugins/__init__.py) defines the
available methods. [TJS types and conversions](rpkrkr/plugins/tjs.py) include
`TjsRuntimeError`, `to_int`, `to_str`, and `TjsObject`.

| Task | API |
| --- | --- |
| Export a TJS global | `function(name, callback)` for a callback that takes `(this, args)`. Use `export(name, value)` for a value or native object. A Python return value of `None` maps to TJS `void`. |
| Extend a native class or object | `method("Class.member", callback)`, `property("Class.member", getter, setter=None)`, and `constant("Object.member", value)`. Use `static=True` on a method or property when it belongs to the class itself. |
| Call into TJS | Use `call(target, *args, this=None)` to call a function. Use `context.tjs` to read and write members, construct objects, or invoke TJS values. |
| Register a KAG tag | `kag_tag(name, handler)` registers a handler that takes `(kag, attrs)`. A tag name starts with a lowercase ASCII letter and contains only lowercase ASCII letters and digits. Return `0` to let the KAG conductor continue normally. |
| Wrap a native call | `intercept(target, handler)` calls `handler(next_call, this, args)`. Forward to `next_call(args)` when the existing implementation should handle the call. |
| Work with graphics | `layer_snapshot(layer)` reads RGBA data. `layer_edit(layer, transform)` commits a same-size RGBA buffer. `context.pixels` provides common pixel operations. |
| Open game files | `context.storage.storage_open(name)` reads logical resources. `storage_output(name)` writes to game storage. Use the storage backend to manage paths and large streams. |
| Schedule work and release resources | `schedule(delay_ms, handler)` delivers work on the game thread and returns a cancellation function. `defer(cleanup)` releases resources on unload or failed installation. `on(event, handler)` supports `ready`, `restore`, and `rollback`. |
| Cache deterministic work | `pure(name, compute, steps=None)` returns a callable for deterministic calculations. Pass every input explicitly. Keep logging, file writes, callbacks, and layer updates outside the cached calculation. |

The SDK's offline **rpkrkr Plugin Development** section has more examples and
reference material, including media, storage, and platform-specific APIs.

## Compatibility and testing

1. Check the original link names, argument handling, result types, errors,
   state changes, and callback order. Preserve completion callbacks when a
   game waits for them.
2. Keep platform-specific imports inside the matching platform branch.
   Use `context.storage.supports_windows_host()` or
   `context.storage.supports_desktop_host()` before using host-specific
   services. Android, iOS, and Web can use logical game storage. Follow the
   interface contract when an operating-system service is unavailable.
3. Keep game state and layer changes on the game thread. Background
   work should hand results back through `context.schedule()` when the
   host supports it. Provide a synchronous or incremental fallback for
   hosts without worker-thread support.
4. Test link, call, unlink, and relink. Exercise bad input, save or restore
   where applicable, and at least one target platform without the
   desktop-only capabilities your plugin uses.
5. Include the platform, SDK version, reproduction steps, and relevant
   compatibility log lines when reporting a problem.
