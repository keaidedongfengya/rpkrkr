# Start the KiriKiri compatibility runtime and load the game's startup script.

init -10 python:
    import os
    import traceback

    from rpkrkr.tjs.native import RenpyBackend
    from rpkrkr.tjs.native_core import _decode_tjs
    from rpkrkr.utils.tpm_manifest import load_tpm_plugins
    from rpkrkr.utils.xp3_layout import find_startup_asset

    _KRKR_STARTUP_ENTRY = find_startup_asset(renpy, "krkr")
    KRKR_AVAILABLE = _KRKR_STARTUP_ENTRY is not None

    #: Keep live interpreter and backend state outside Ren'Py saves.
    from rpkrkr.runtime import SessionDict as _SessionDict
    krkr_state = _SessionDict()

    _KRKR_AUTO = (
        "", "scenario/", "system/", "image/", "bgimage/",
        "fgimage/", "sound/", "bgm/", "video/", "movie/", "others/", "rule/",
    )

    def _krkr_text_encoding():
        return getattr(renpy.store, "KRKR_TEXT_ENCODING", "auto")

    def krkr_read(name, storage=None):
        if storage is None:
            storage = krkr_state.get("storage")
        if storage is None:
            storage = RenpyBackend(asset_root="krkr", search_paths=_KRKR_AUTO,
                                   text_encoding=_krkr_text_encoding())
        try:
            return _decode_tjs(storage.storage_read(name), storage.text_encoding)
        except FileNotFoundError:
            return None

    def krkr_launch_settings(fallback_title=None, fallback_size=None):
        from rpkrkr.utils.config_tjs import project_window_scripts, read_launch_settings

        source = override = None
        if KRKR_AVAILABLE:
            try:
                source = krkr_read("Config.tjs")
            except (OSError, UnicodeError) as error:
                renpy.write_log("KRKR: could not read startup configuration: %r", error)
            try:
                override = krkr_read("UpdateConfig.tjs")
            except (OSError, UnicodeError) as error:
                renpy.write_log("KRKR: could not read startup configuration override: %r", error)
            try:
                return read_launch_settings(source, fallback_title or "A Ren'Py Game", fallback_size,
                                            override=override,
                                            scripts=project_window_scripts(renpy, "krkr", lazy=True),
                                            encoding=_krkr_text_encoding())
            except (OSError, ValueError) as error:
                renpy.write_log("KRKR: could not scan startup settings: %r", error)
        return read_launch_settings(source, fallback_title or "A Ren'Py Game", fallback_size, override=override)

    def krkr_boot():
        """Initialize the compatibility runtime and execute the selected startup script."""
        if krkr_state.get("booted"):
            return True
        if not KRKR_AVAILABLE:
            return False
        previous = krkr_state.get("backend")
        if previous is not None:
            _krkr_close_runtime_preparation()
            krkr_state.clear()

        from rpkrkr.tjs.interp import Interpreter
        from rpkrkr.tjs.native_core import install_core
        from rpkrkr.tjs.native_gui import RenpyGuiBackend, install_gui_native
        from rpkrkr.kag.native_kag import install_kagparser_class

        interp = Interpreter()
        backend = RenpyGuiBackend()
        storage = RenpyBackend(log=backend.log, asset_root="krkr", search_paths=_KRKR_AUTO,
                               text_encoding=_krkr_text_encoding())
        backend.storage = storage
        backend.log("KRKR: 初始化兼容层 (%s)" % storage.get_os_name())
        install_core(interp, storage)

        # KAG conditions, expression attributes, and embedded text use the TJS evaluator.
        def _kag_eval(expr):
            try:
                return interp.eval_source(expr, "<kag exp>")
            except Exception as e:
                krkr_state.setdefault("eval_errors", []).append(
                    "%s: %r" % (expr, e))
                raise

        # Expose KAG's native layout constants before the startup scripts use them.
        try:
            interp.run_source(
                "var sttLeft = 0; var sttTop = 1; var sttRight = 2;"
                " var sttBottom = 3;"
                " var ststNoStay = 0; var ststStayDest = 1; var ststStaySrc = 2;")
        except Exception:
            pass
        install_gui_native(interp, backend)
        import renpy as engine
        scenario_blocks = os.environ.get("KRKR_SCENARIO_BLOCK_CACHE", "1") != "0"
        story_window = os.environ.get("KRKR_STORY_WINDOW", "1") != "0"
        install_kagparser_class(
            interp, lambda name: krkr_read(name, storage), _kag_eval,
            scenario_blocks=getattr(renpy.store, "KRKR_SCENARIO_BLOCK_CACHE", scenario_blocks),
            scenario_temporary=not (engine.mobile or engine.emscripten),
            story_window=getattr(renpy.store, "KRKR_STORY_WINDOW", story_window))

        startup, startup_asset = _KRKR_STARTUP_ENTRY
        _krkr_setup_plugin_cache(backend)
        try:
            interp.plugins.load_startup_plugins(load_tpm_plugins(renpy, "krkr"))
            with renpy.open_file(startup_asset, encoding=False) as startup_stream:
                interp.run_source(startup_stream.read(), startup,
                                  encoding=storage.text_encoding)
            kag = interp.get_global("kag")
            if kag is not None:
                interp.plugins.bind_kag(kag)
        except Exception as e:
            detail = repr(e)
            val = getattr(e, "value", None)
            try:
                msg = val.get("message") if hasattr(val, "get") else None
                if msg:
                    detail = "%r message=%r" % (e, msg)
            except Exception:
                pass
            krkr_state["boot_error"] = detail
            backend.log("KRKR: startup 失败: %s\n%s" % (detail, traceback.format_exc()))
            renpy.write_log("KRKR: startup failed: %s", detail)
            _krkr_close_runtime_preparation(backend, interp)
            return False

        system = interp.get_global("System")
        if not backend.windows and interp.get_member(system, "exitOnNoWindowStartup"):
            _krkr_close_runtime_preparation(backend, interp)
            storage.quit()

        conductor = kag.get("conductor") if kag is not None else None

        global krkr_render_root
        render_window = kag if kag is not None else backend.main_window
        if render_window is not None:
            krkr_render_root = KAGRoot(
                render_window, backend.images, backend.texts, backend.rects,
                backend=backend)
            backend.root = krkr_render_root
            renpy.show("krkr_root", what=krkr_render_root)

        krkr_state["storage"] = storage
        krkr_state["interp"] = interp
        krkr_state["kag"] = kag
        try:
            backend.kag = kag       # The video backend reads KAG's skip settings.
        except Exception:
            pass
        # Preserve rendering assets alongside KAG's saved layer properties.
        try:
            _krkr_wrap_layer_store(interp, kag, backend)
        except Exception:
            pass
        _krkr_wrap_bookmark_load(interp, kag, backend)
        try:
            from rpkrkr.kag.native_kag import TAG_HOOK
            TAG_HOOK["fn"] = krkr_tag_hook
        except Exception:
            pass
        krkr_state["conductor"] = conductor
        krkr_state["timer"] = conductor.get("timer") if conductor is not None else None
        krkr_state["backend"] = backend
        krkr_state["booted"] = True
        _krkr_setup_runtime_prefetch(backend)
        _krkr_setup_dynamic_images(backend)
        try:
            krkr_preload_images()
        except Exception:
            pass
        # Record the active root identity for diagnostics.
        try:
            krkr_state["_root_obj_id"] = id(krkr_render_root) if krkr_render_root is not None else None
        except Exception:
            pass

        # Ensure the periodic callback is registered for the running project.
        try:
            if krkr_periodic not in renpy.config.periodic_callbacks:
                renpy.config.periodic_callbacks.append(krkr_periodic)
        except Exception:
            pass
        interp.plugins.emit("ready")
        return True

    KRKR_PRELOAD_IMAGES = (
        "krkr/bgimage/cgimage023.bmp",
        "krkr/bgimage/cgimage024.bmp",
        "krkr/bgimage/menu-a.bmp",
        "krkr/bgimage/menu-b.bmp",
        "krkr/bgimage/gallery.bmp",
        "krkr/rule/ban.png",
    )

    def _krkr_wrap_layer_store(interp, kag, backend):
        from rpkrkr.tjs.interp import NativeFunction, TjsObject
        if kag is None or backend is None:
            return
        wrapped = 0
        for pk in ("fore", "back"):
            pg = kag.get(pk)
            if pg is None:
                continue
            layers = []
            try:
                layers.append(pg.get("base"))
                layers += list(pg.get("messages").items)
                layers += list(pg.get("layers").items)
            except Exception:
                pass
            for lay in layers:
                if lay is None:
                    continue
                orig = lay.get("store")
                if not hasattr(orig, "call"):
                    continue

                def wrap_store(o):
                    def w(this, args):
                        dic = o.call(interp, this, args)
                        try:
                            entry = backend.loaded.get(id(this))
                            if dic is not None:
                                entry = entry or {}
                                dic.set("storage", entry.get("storage") or "")
                        except Exception:
                            pass
                        return dic
                    return NativeFunction("store", w)

                def wrap_restore(o):
                    def w(this, args):
                        result = o.call(interp, this, args)
                        data = args[0] if args else None
                        if isinstance(data, TjsObject) and "storage" in data.props:
                            _krkr_restore_layer_storage(backend, this, data.get("storage"))
                        return result
                    return NativeFunction("restore", w)

                try:
                    lay.set("store", wrap_store(orig))
                    restore = lay.get("restore")
                    if hasattr(restore, "call"):
                        lay.set("restore", wrap_restore(restore))
                    wrapped += 1
                except Exception:
                    pass
        try:
            backend.log("layer store wrapped: %d" % wrapped)
        except Exception:
            pass

    def krkr_preload_images():
        """Warm the image cache for the configured assets once per session."""
        if krkr_state.get("_preloaded"):
            return
        krkr_state["_preloaded"] = True
        import renpy as _r
        n = 0
        storage = krkr_state.get("storage")
        for original in KRKR_PRELOAD_IMAGES:
            rel = (storage.asset_path(original.removeprefix("krkr/"))
                   if storage is not None else original)
            if not rel or not _r.loadable(rel):
                continue
            try:
                # Populate Ren'Py's image cache so later lookups can reuse the decoded image.
                _im = _r.display.im.image(rel)
                _r.display.im.cache.get(_im)
                n += 1
            except Exception as _e:
                try:
                    be = krkr_state.get("backend")
                    if be is not None:
                        be.log("preload FAIL %r %r" % (rel, _e))
                except Exception:
                    pass
        try:
            be = krkr_state.get("backend")
            if be is not None:
                be.log("preload images: %d" % (n,))
        except Exception:
            pass

    def _krkr_restore_layer_storage(backend, layer, storage):
        entry = backend.loaded.get(id(layer))
        if (storage and entry is not None and entry.get("storage") == storage
                and layer._rpkrkr_image_storage == storage):
            # The script already restored this image. Loading it again would
            # discard its native bitmap, including the province plane.
            if not hasattr(layer.get("processProvince"), "call"):
                entry.pop("map_disabled", None)
            return
        name = layer.get("_name")
        window = layer.get("window")
        images = window.get("_krkr_images") if window is not None else None
        layer._rpkrkr_image_storage = storage or ""
        layer.set("_pixels", None)
        if images is not None and name:
            images.set(name, storage or "")
        if storage:
            backend.load_image(layer, storage)
        else:
            if entry is not None:
                entry["storage"] = ""
                entry.pop("pixels", None)
            backend.images.pop(id(layer), None)

    def krkr_active_conductor():
        kag = krkr_state.get("kag")
        return kag.get("conductor") if kag is not None else krkr_state.get("conductor")

    def _krkr_active_parser():
        conductor = krkr_active_conductor()
        return conductor.get("_parser") if conductor is not None else None

    def _krkr_learning_parser():
        conductor = krkr_active_conductor()
        if conductor is not None and conductor.get("inProcessing"):
            return conductor.get("_parser")

    def krkr_scenario_cache_stats():
        parser = _krkr_active_parser()
        return parser.get_scenario_cache_stats() if parser is not None else None

    def _krkr_setup_dynamic_images(backend):
        import renpy as engine
        enabled = os.environ.get("KRKR_DYNAMIC_IMAGE_PREPARATION", "1") == "1"
        if not getattr(renpy.store, "KRKR_DYNAMIC_IMAGE_PREPARATION", enabled):
            return
        from rpkrkr.dynamic_images import DynamicImagePreparation
        prefetch = backend.runtime_prefetch
        backend.runtime_dynamic_images = DynamicImagePreparation(
            mobile=engine.mobile or engine.emscripten,
            submit=prefetch._submit if prefetch is not None else None,
            cooperative=engine.emscripten,
            schedule=engine.asynctask.create_task if engine.emscripten else None,
            epoch=_krkr_runtime_image_epoch if engine.emscripten else None)

    def _krkr_runtime_image_epoch():
        from rpkrkr.prefetch import RuntimePrefetch
        parser = _krkr_active_parser()
        if parser is not None:
            return RuntimePrefetch._epoch(parser), RuntimePrefetch._route(parser)

    def _krkr_plugin_parser():
        from rpkrkr.kag.parser import KAGParser
        from rpkrkr.tjs.interp import TjsObject

        # The prediction path uses stored fields only. TJS property access
        # and handlers belong to normal KAG execution.
        kag = krkr_state.get("kag")
        conductor = kag.props.get("conductor") if type(kag) is TjsObject else None
        parser = conductor.props.get("_parser") if type(conductor) is TjsObject else None
        return parser if type(parser) is KAGParser else None

    def _krkr_setup_plugin_cache(backend):
        import renpy as engine

        enabled = os.environ.get("KRKR_PLUGIN_SMART_CACHE", "1") == "1"
        if not getattr(engine.store, "KRKR_PLUGIN_SMART_CACHE", enabled):
            return
        from rpkrkr.kag.scenario import scenario_generation
        from rpkrkr.plugin_cache import RuntimePluginCache
        from rpkrkr.prefetch import estimated_bytes

        def epoch():
            parser = _krkr_plugin_parser()
            if parser is None:
                return (None, scenario_generation()), None
            return ((id(parser), parser.runtime_generation, scenario_generation()),
                    (parser.runtime_transfer_serial, parser.storage_name, parser.label))

        def submit(*args):
            return backend.runtime_prefetch._submit(*args)

        backend.runtime_plugin_cache = RuntimePluginCache(
            lambda: estimated_bytes(engine, backend, _krkr_plugin_parser(), include_prepared_images=True),
            mobile=engine.mobile, web=engine.emscripten, epoch=epoch,
            submit=None if engine.emscripten else submit,
            schedule=getattr(getattr(engine, "asynctask", None), "create_task", None) if engine.emscripten else None)

    def _krkr_setup_runtime_prefetch(backend):
        import renpy as engine

        enabled = os.environ.get("KRKR_RUNTIME_PREFETCH", "0") == "1"
        enabled = getattr(renpy.store, "KRKR_RUNTIME_PREFETCH", enabled)
        pixel_cache = os.environ.get("KRKR_RUNTIME_PIXEL_CACHE", "0") == "1"
        pixel_cache = getattr(renpy.store, "KRKR_RUNTIME_PIXEL_CACHE", pixel_cache)
        predict = os.environ.get("KRKR_DYNAMIC_FILE_PREDICTION", "1") == "1"
        predict = getattr(renpy.store, "KRKR_DYNAMIC_FILE_PREDICTION", predict)
        plugin_cache = backend.runtime_plugin_cache is not None
        if not (enabled or pixel_cache or predict or plugin_cache):
            return
        try:
            if pixel_cache:
                from rpkrkr.tjs.layer_pixels import RuntimePixelCache
                backend.runtime_pixel_cache = RuntimePixelCache(
                    byte_limit=(1 if engine.mobile or engine.emscripten else 4) * 1024 * 1024,
                    entry_limit=256 if engine.mobile or engine.emscripten else 512)
            from rpkrkr.prefetch import RuntimePrefetch

            if engine.emscripten:
                if predict:
                    from rpkrkr.callback_images import CallbackImagePrediction
                    backend.callback_image_prediction = CallbackImagePrediction(
                        engine, backend, _krkr_runtime_image_epoch, None, mobile=True, schedule=engine.asynctask.create_task)
                    backend.runtime_image_factory = KAGPrefetchImage
                return
            if not (enabled or predict or plugin_cache):
                return
            from rpkrkr.prefetch import RuntimeLearning
            learning_enabled = os.environ.get("KRKR_RUNTIME_LEARNING", "0") == "1"
            learning = (RuntimeLearning() if enabled and
                        getattr(renpy.store, "KRKR_RUNTIME_LEARNING", learning_enabled) else None)
            backend.runtime_learning = learning
            backend.runtime_parser = _krkr_learning_parser
            backend.runtime_prefetch = RuntimePrefetch(engine, backend, _krkr_active_parser,
                                                       mobile=engine.mobile, learning=learning, enabled=enabled)
            if learning is not None and backend.runtime_pixel_cache is not None:
                backend.runtime_pixel_cache.preparation = backend.runtime_prefetch
            if predict:
                from rpkrkr.callback_images import CallbackImagePrediction
                backend.callback_image_prediction = CallbackImagePrediction(
                    engine, backend, _krkr_runtime_image_epoch, backend.runtime_prefetch._submit, mobile=engine.mobile)
            if enabled or predict:
                backend.runtime_image_factory = KAGPrefetchImage
        except Exception:
            pass

    def _krkr_runtime_prefetch_tick(backend):
        prefetch = backend.runtime_prefetch
        dynamic = backend.runtime_dynamic_images
        prediction = backend.callback_image_prediction
        plugins = backend.runtime_plugin_cache
        if prefetch is None and dynamic is None and prediction is None and plugins is None:
            return
        can_prepare = (backend.video is None and not backend.layer_movies
                       and backend.transition_request is None
                       and not getattr(backend.root, "_trans_pending", False))
        if prefetch is not None and prefetch.enabled:
            try:
                kag = krkr_state.get("kag")
                waiting = kag is not None and bool(kag.get("clickWaiting"))
                prefetch.update(_krkr_active_parser(), waiting, can_prepare=can_prepare)
            except Exception:
                prefetch.reset()
        if dynamic is None and prediction is None and plugins is None:
            return
        import renpy as engine
        from rpkrkr.prefetch import estimated_bytes

        def estimate():
            return estimated_bytes(engine, backend, _krkr_active_parser(), include_prepared_images=True)

        if dynamic is not None:
            try:
                dynamic.advance(can_prepare and (prefetch is None or not prefetch.busy)
                                and (prediction is None or not prediction.busy)
                                and (plugins is None or not plugins.busy), estimate)
            except Exception:
                dynamic.reset()
        if prediction is not None:
            try:
                prediction.advance(can_prepare and (prefetch is None or not prefetch.busy)
                                   and (dynamic is None or not dynamic.busy)
                                   and (plugins is None or not plugins.busy), estimate)
            except Exception:
                prediction.reset()
        if plugins is not None:
            plugins.advance(can_prepare and (prefetch is None or not prefetch.busy)
                            and (dynamic is None or not dynamic.busy)
                            and (prediction is None or not prediction.busy))

    def _krkr_reset_runtime_prefetch():
        backend = krkr_state.get("backend")
        if backend is not None:
            if backend.runtime_prefetch is not None:
                backend.runtime_prefetch.reset()
            if backend.runtime_learning is not None:
                backend.runtime_learning.reset()
            if backend.runtime_pixel_cache is not None:
                backend.runtime_pixel_cache.clear()
            if backend.runtime_dynamic_images is not None:
                backend.runtime_dynamic_images.reset()
            if backend.callback_image_prediction is not None:
                backend.callback_image_prediction.reset()
            if backend.runtime_plugin_cache is not None:
                backend.runtime_plugin_cache.reset()

    def _krkr_close_runtime_preparation(backend=None, interp=None):
        if backend is None:
            backend = krkr_state.get("backend")
        if interp is None:
            interp = krkr_state.get("interp")
        if backend is None:
            return
        try:
            if interp is not None:
                interp.plugins.close()
        finally:
            _krkr_close_runtime_caches(backend)

    def _krkr_close_runtime_caches(backend):
        if backend.runtime_plugin_cache is not None:
            backend.runtime_plugin_cache.close()
        if backend.runtime_dynamic_images is not None:
            backend.runtime_dynamic_images.close()
        if backend.callback_image_prediction is not None:
            backend.callback_image_prediction.reset()
        if backend.runtime_prefetch is not None:
            backend.runtime_prefetch.close()

    def _krkr_reset_after_rollback():
        import renpy as engine
        from weakref import ref

        if not engine.game.after_rollback:
            return
        context = engine.game.context()
        seen = krkr_state.get("plugin_restore_context")
        if seen is not None and seen() is context:
            return
        # Each rollback installs a new Context. An interaction can restart,
        # and Ren'Py also sets after_rollback when loading a save.
        krkr_state["plugin_restore_context"] = ref(context)
        _krkr_reset_runtime_prefetch()
        _krkr_emit_plugin_restore("rollback")

    def _krkr_emit_plugin_restore(event):
        interp = krkr_state.get("interp")
        if interp is not None:
            kag = interp.global_scope.vars.get("kag")
            if kag is not None:
                interp.plugins.bind_kag(kag, tolerate_conflicts=True)
            interp.plugins.emit(event)

    def _krkr_after_load():
        import renpy as engine
        from weakref import ref

        krkr_state["plugin_restore_context"] = ref(engine.game.context())
        _krkr_reset_runtime_prefetch()
        _krkr_emit_plugin_restore("restore")

    def krkr_runtime_prefetch_stats():
        backend = krkr_state.get("backend")
        if backend is None:
            return {}
        result = dict(backend.runtime_prefetch.stats) if backend.runtime_prefetch is not None else {}
        if backend.runtime_learning is not None:
            result["learning"] = backend.runtime_learning.snapshot()
        if backend.runtime_pixel_cache is not None:
            result["pixels"] = backend.runtime_pixel_cache.snapshot()
        if backend.runtime_dynamic_images is not None:
            result["dynamic"] = backend.runtime_dynamic_images.snapshot()
        if backend.callback_image_prediction is not None:
            result["callback_images"] = backend.callback_image_prediction.snapshot()
        if backend.runtime_plugin_cache is not None:
            result["plugins"] = backend.runtime_plugin_cache.snapshot()
        return result

    def krkr_runtime_index(label=None):
        """Read the parser's static KS index for diagnostics and later prefetch.

        This helper is intentionally opt-in. It only reads metadata already
        built by KAGParser and never asks TJS to evaluate a line or execute a
        branch, so normal gameplay keeps the original semantic path.
        """
        try:
            conductor = krkr_active_conductor()
            parser = conductor.get("_parser") if conductor is not None else None
            if parser is None:
                return None
            interp = krkr_state.get("interp")
            method = parser.get("getScenarioIndex")
            if not hasattr(method, "call"):
                return None
            index = method.call(interp, parser, [])
            if label is None:
                return index
            nodes = parser.get("getExecutionNodes")
            return nodes.call(interp, parser, [label]) if hasattr(nodes, "call") else None
        except Exception:
            return None

    def krkr_runtime_node(line=None):
        """Read one static secondary node without changing parser state."""
        try:
            conductor = krkr_active_conductor()
            parser = conductor.get("_parser") if conductor is not None else None
            if parser is None:
                return None
            interp = krkr_state.get("interp")
            method = parser.get("getExecutionNode")
            if not hasattr(method, "call"):
                return None
            args = [] if line is None else [line]
            return method.call(interp, parser, args)
        except Exception:
            return None

    def krkr_runtime_graph():
        """Return the bounded graph of tags already observed this run."""
        try:
            conductor = krkr_active_conductor()
            parser = conductor.get("_parser") if conductor is not None else None
            if parser is None:
                return None
            method = parser.get("getRuntimeGraph")
            interp = krkr_state.get("interp")
            return method.call(interp, parser, []) if hasattr(method, "call") else None
        except Exception:
            return None

    def krkr_release_stale_waits():
        """Release waits whose timers or sound buffers can no longer signal completion."""
        if krkr_state.get("modal_window") is not None:
            return 0
        try:
            co = krkr_active_conductor()
            if co is None:
                return 0
            wu = co.get("waitUntil")
            if wu is None:
                return 0
            kag = krkr_state.get("kag")
            interp = krkr_state.get("interp")
            be = krkr_state.get("backend")
            se = kag.get("se") if kag is not None else None
            tot = co.get("timeOutTimer")
            trg = co.get("trigger")
            n = 0
            for k in list(wu.keys()):
                ks = str(k)
                release = False
                if ks.startswith("sestop"):
                    try:
                        idx = int(ks[len("sestop"):] or 0)
                        buf = se.items[idx] if se is not None else None
                        channel = buf.get("_channel") if buf is not None else None
                        release = not channel or be.audio_buffers.get(channel) is not buf
                    except Exception:
                        release = True
                elif ks == "trans":
                    # A click can arrive after beginTransition queues work and before render starts it.
                    root = be.root if be is not None else None
                    queued = be is not None and be.transition_request is not None
                    active = root is not None and (root._trans_pending or root._trans_disp is not None
                                                   or root._trans_finished is not None)
                    release = not (queued or active)
                elif ks == "timeout":
                    try:
                        release = not bool(tot.get("enabled")) if tot is not None else True
                    except Exception:
                        release = True
                if release:
                    try:
                        if trg is None:
                            raise RuntimeError("no trigger")
                        trg.call(interp, co, [k])
                        n += 1
                    except Exception as _re:
                        try:
                            be.log("release EXC %r k=%r trg=%r interp=%r" % (
                                _re, k, trg, interp is not None))
                        except Exception:
                            pass
            if n:
                try:
                    be.log("stale waits released: %d" % n)
                except Exception:
                    pass
            return n
        except Exception:
            return 0

    def krkr_step():
        """Advance the conductor and report whether it is still running."""
        if krkr_state.get("modal_window") is not None:
            # showModal can be called while the conductor is evaluating a tag.
            # Its nested interaction pumps normal events, but elapsed dialog
            # time must never trip the conductor's recovery or fallback timer.
            krkr_state["_inproc_since"] = 0.0
            krkr_state["_wait_empty_since"] = 0.0
            return False
        import time as _t
        conductor = krkr_active_conductor()
        # Clear the processing flag if a failed callback left it set.
        try:
            _co_ip = conductor
            if _co_ip is not None and bool(_co_ip.get("inProcessing")):
                _now_ip = _t.time()
                _s_ip = float(krkr_state.get("_inproc_since") or 0.0)
                if not _s_ip:
                    krkr_state["_inproc_since"] = _now_ip
                elif _now_ip - _s_ip > 1.0:
                    krkr_state["_inproc_since"] = 0.0
                    try:
                        _co_ip.set("inProcessing", False)
                        _co_ip.set("reentered", False)
                        _co_ip.set("pending", None)
                        krkr_state.get("backend").log("unstick: inProcessing reset")
                    except Exception:
                        pass
            else:
                krkr_state["_inproc_since"] = 0.0
        except Exception:
            pass
        # Resume a conductor restored in the wait state with no pending signals.
        try:
            _co_em = conductor
            if _co_em is not None and int(_co_em.get("status") or 0) == 2:
                _wu_em = _co_em.get("waitUntil")
                _n_em = len(list(_wu_em.keys())) if _wu_em is not None else 0
                if _n_em == 0:
                    _now_em = _t.time()
                    _since_em = float(krkr_state.get("_wait_empty_since") or 0.0)
                    if not _since_em:
                        krkr_state["_wait_empty_since"] = _now_em
                    elif _now_em - _since_em > 0.5:
                        krkr_state["_wait_empty_since"] = 0.0
                        try:
                            _co_em.get("run").call(krkr_state.get("interp"), _co_em, [False])
                            krkr_state.get("backend").log("unstick: run() (empty wait)")
                        except Exception:
                            pass
                else:
                    krkr_state["_wait_empty_since"] = 0.0
        except Exception:
            pass
        timer = conductor.get("timer") if conductor is not None else None
        interp = krkr_state.get("interp")
        if timer is None or interp is None:
            return False
        if not interp.get_member(timer, "enabled"):
            return False
        # Respect the timer interval used for text pacing and scripted waits.
        now = _t.time()
        try:
            interval = int(interp.get_member(timer, "interval") or 0)
        except Exception:
            interval = 0
        if interval > 0:
            # Leave positive intervals to the scheduled native timer.
            try:
                last = float(timer.get("_last_fire") or 0.0)
            except Exception:
                last = 0.0
            # Use the fallback when the timer has never fired.
            if last and (now - last) < (interval / 1000.0) * 4 + 0.35:
                return True
            if not last:
                krkr_state["_stall_heal"] = krkr_state.get("_stall_heal", 0) + 1
        if interval > 0 and now < krkr_state.get("next_fire", 0.0):
            return True
        try:
            timer.get("fire").call(interp, timer, [])
        except Exception as e:
            # Record the exception in the backend log even when Ren'Py logging is disabled.
            detail = repr(e)
            val = getattr(e, "value", None)
            try:
                msg = val.get("message") if hasattr(val, "get") else None
                if msg:
                    detail = "%r message=%r" % (e, msg)
            except Exception:
                pass
            krkr_state["last_error"] = detail
            backend = krkr_state.get("backend")
            if backend is not None:
                if backend.runtime_learning is not None:
                    backend.runtime_learning.cancel_visit()
                backend.log("KRKR: 主循环异常: %s\n%s" % (detail, traceback.format_exc()))
            renpy.log("KRKR: 主循环异常: %s" % (detail,))
            return False
        try:
            interval = int(interp.get_member(timer, "interval") or 0)
        except Exception:
            interval = 0
        krkr_state["next_fire"] = now + (max(0, interval) / 1000.0)
        return True

    def krkr_alive():
        conductor = krkr_active_conductor()
        timer = conductor.get("timer") if conductor is not None else None
        interp = krkr_state.get("interp")
        if timer is None or interp is None:
            return False
        return bool(interp.get_member(timer, "enabled"))

    def krkr_tick():
        """Advance the runtime from the game screen's repeating timer."""
        backend = krkr_state.get("backend")
        if backend is not None:
            # A blocking host dialog runs an inner interaction while the TJS
            # call is still on the stack. Leave timers and runaway recovery
            # suspended until the dialog returns.
            if backend.storage.legacy_dialog_active:
                return
            backend.run_pending()
        # Commit transitions and notify KAG outside the render callback.
        root = krkr_render_root
        if root is not None:
            root.step_mouse_keys()
            try:
                root.flush_transition()
            except Exception:
                pass
        if krkr_state.get("booted"):
            try:
                _hb = krkr_state.get("_hb_next") or 0.0
                import time as _tb
                if _tb.time() >= float(_hb):
                    krkr_state["_hb_next"] = _tb.time() + 2.0
                    backend.log("HB step")
            except Exception:
                pass
            krkr_step()
        conductor = krkr_active_conductor()
        if conductor is not None:
            krkr_state["label"] = conductor.get("curLabel") or ""
            krkr_state["line"] = conductor.get("curLine") or 0
        # Request a redraw after KAG updates the scene.
        if root is not None:
            try:
                renpy.redraw(root, 0)
            except Exception:
                pass
        _krkr_refresh_input_ui()

    def _krkr_refresh_input_ui():
        # Redrawing the scene need not rebuild the screens and reset mouse focus.
        touch = renpy.variant("touch") and krkr_can_right_click()
        save = krkr_can_save() if (renpy.get_screen("krkr_menu") or renpy.get_screen("save")) else None
        load = krkr_can_load() if (renpy.get_screen("krkr_menu") or renpy.get_screen("load")) else None
        state = (touch, save, load)
        previous = krkr_state.get("input_ui", state)
        krkr_state["input_ui"] = state
        if touch != previous[0] or any(old is not None and new is not None and old != new
                                      for old, new in zip(previous[1:], state[1:])):
            renpy.restart_interaction()

    # ------------------------------------------------------------------
    # Log stalls, empty frames, and thread stacks without altering game state.
    # ------------------------------------------------------------------
    _wd = {"rc": -1, "n": 0, "dumps": 0, "drawn0": 0, "bdumps": 0}

    def _wd_capture(backend, tag, extra):
        try:
            import sys as _sys
            import io as _io
            import traceback as _tb
            backend.log("%s %s" % (tag, extra))
            for _tid, _frame in list(_sys._current_frames().items()):
                _buf = _io.StringIO()
                _tb.print_stack(_frame, file=_buf)
                _txt = " | ".join(
                    _l.strip() for _l in _buf.getvalue().splitlines()[-20:])
                backend.log("  th %s: %s" % (_tid, _txt[:2400]))
        except Exception:
            pass

    def _watchdog(backend):
        try:
            _rc = krkr_state.get("render_count", 0)
            if not krkr_state.get("booted"):
                _wd["rc"] = _rc
                _wd["n"] = 0
                _wd["drawn0"] = 0
                return
            _co = krkr_active_conductor()
            _label = _co.get("curLabel") if _co is not None else None
            _line = _co.get("curLine") if _co is not None else None
            _movie = backend.video is not None
            _pos = None
            if _movie:
                _pos = renpy.music.get_pos(backend.video["channel"])

            # Periodically report rendering activity for stall diagnostics.
            try:
                import time as _tm2
                if _tm2.time() - _wd.get("beat", 0.0) > 3.0:
                    _wd["beat"] = _tm2.time()
                    _root = krkr_render_root
                    _root_ok = id(_root) == krkr_state.get("_root_obj_id")
                    backend.log(
                        "BEAT rc=%r trans=%r pending_req=%r root_ok=%r "
                        "label=%r line=%r drawn=%r pos=%r" % (
                            _rc,
                            getattr(_root, "_trans_start", None) is not None,
                            getattr(backend, "transition_request", None),
                            _root_ok, _label, _line,
                            krkr_state.get("drawn"), _pos))
            except Exception:
                pass

            if _rc == _wd["rc"] and not _movie:
                _wd["n"] += 1
                if _wd["n"] in (12, 60, 240) and _wd["dumps"] < 9:
                    _wd["dumps"] += 1
                    _wd_capture(backend, "STALL#%d" % _wd["dumps"],
                                "ticks=%d label=%r line=%r drawn=%r" % (
                                    _wd["n"], _label, _line, krkr_state.get("drawn")))
            else:
                _wd["rc"] = _rc
                _wd["n"] = 0

            if krkr_state.get("drawn") == 0 and not _movie:
                _wd["drawn0"] += 1
                if _wd["drawn0"] in (150, 600) and _wd["bdumps"] < 6:
                    _wd["bdumps"] += 1
                    _wd["drawn0"] = 0
                    _wd_capture(backend, "BLANK#%d" % _wd["bdumps"],
                                "label=%r line=%r drawn=0" % (_label, _line))
            else:
                _wd["drawn0"] = 0
        except Exception:
            pass

    def krkr_periodic():
        backend = krkr_state.get("backend")
        if backend is not None and backend.storage.legacy_dialog_active:
            return
        krkr_state["ticks"] = krkr_state.get("ticks", 0) + 1
        if backend is None:
            return
        _watchdog(backend)
        if backend.video is not None:
            krkr_cancel_right_click()
        backend.run_pending()
        # Restore the live displayable if save or rollback changes the store reference.
        try:
            import renpy as _rpy
            _live = getattr(backend, "root", None)
            _cur = krkr_render_root
            if _live is not None and _cur is not _live:
                backend.log("root heal: store=%r live=%r" % (
                    id(_cur), id(_live)))
                globals()["krkr_render_root"] = _live
                krkr_state["_root_obj_id"] = id(_live)
                try:
                    _rpy.show("krkr_root", what=_live)
                except Exception:
                    pass
                try:
                    _rpy.restart_interaction()
                except Exception:
                    pass
        except Exception:
            pass
        root = krkr_render_root
        if root is not None:
            try:
                root.flush_transition()
            except Exception:
                pass
        if krkr_state.get("booted"):
            krkr_step()
            _krkr_runtime_prefetch_tick(backend)
        conductor = krkr_active_conductor()
        if conductor is not None:
            krkr_state["label"] = conductor.get("curLabel") or ""
            krkr_state["line"] = conductor.get("curLine") or 0
        interp = krkr_state.get("interp")
        timer = conductor.get("timer") if conductor is not None else None
        if interp is not None and timer is not None:
            try:
                krkr_state["timer_enabled"] = bool(interp.get_member(timer, "enabled"))
            except Exception:
                krkr_state["timer_enabled"] = None


init 0 python:
    config.periodic_callbacks.append(krkr_periodic)
    config.after_load_callbacks.append(_krkr_after_load)
    config.quit_callbacks.append(_krkr_close_runtime_preparation)
    config.start_interact_callbacks.append(_krkr_reset_after_rollback)

    def krkr_host_quit():
        backend = krkr_state.get("backend")
        if backend is None:
            Quit()()
            return
        # A repeated window close must not bypass a script's close query.
        renpy.game.interface.quit_time = 0
        window = krkr_state.get("modal_window") or backend.main_window
        if window is None:
            renpy.quit()
            return
        backend.schedule(0, lambda: backend.request_window_close(window))

    if KRKR_AVAILABLE:
        config.quit_action = krkr_host_quit
        from rpkrkr.tjs.keyboard import disable_host_keyboard_shortcuts

        disable_host_keyboard_shortcuts(config, _default_keymap.keymap)
        # The compatibility layer also owns mouse right-click.
        for _km in (config.keymap, config.default_keymap):
            if "mouseup_3" in _km.get("game_menu", ()):
                _km["game_menu"].remove("mouseup_3")
        renpy.clear_keymap_cache()

    # ------------------------------------------------------------------
    # Tag diagnostics and layer option synchronization.
    # ------------------------------------------------------------------
    KRKR_TAG_LOG_LIMIT = [400]

    def _krkr_find_message_layer(be, name, page):
        """Resolve a named layer on the requested KAG page."""
        try:
            import re as _re
            m = _re.search(r"(\d+)$", str(name or "message0"))
            idx = m.group(1) if m else "0"
        except Exception:
            idx = "0"
        prefix = "裏" if str(page or "fore").lower() == "back" else "表"
        want = prefix + "メッセージレイヤ" + idx
        try:
            for entry in list(getattr(be, "loaded", {}).values()):
                ly = entry.get("layer")
                if ly is None:
                    continue
                try:
                    if str(ly.get("_name") or "") == want:
                        return ly
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def _apply_to_layer(ly, tag):
        pairs = (("left", "left", int), ("top", "top", int),
                 ("width", "width", int), ("height", "height", int),
                 ("marginL", "marginl", int), ("marginT", "margint", int),
                 ("marginR", "marginr", int), ("marginB", "marginb", int),
                 ("frameOpacity", "opacity", int),
                 ("frameColor", "color", int))
        for dst, src, cast in pairs:
            v = tag.get(src)
            if v is None or v == "":
                continue
            try:
                ly.set(dst, cast(v))
            except Exception:
                pass
        if tag.get("frame") is not None:
            try:
                ly.set("frameGraphic", str(tag.get("frame") or ""))
            except Exception:
                pass
        if tag.get("visible") is not None:
            try:
                ly.set("visible", str(tag.get("visible")).lower()
                       not in ("false", "0", ""))
            except Exception:
                pass
        return True

    def _krkr_find_layer_for_tag(tag):
        """Resolve the layer and page attributes of a KAG tag."""
        try:
            kag = krkr_state.get("kag")
            if kag is None:
                return None
            page = str(tag.get("page") or "fore").lower()
            name = str(tag.get("layer") or "base")
            pg = kag.get("back") if page == "back" else kag.get("fore")
            if pg is None:
                return None
            if name in ("base", ""):
                return pg.get("base")
            if name.startswith("message"):
                try:
                    idx = int(name[len("message"):] or 0)
                except Exception:
                    idx = 0
                items = list(getattr(pg.get("messages"), "items", []) or [])
                if 0 <= idx < len(items):
                    return items[idx]
                return None
            try:
                idx = int(name)
            except Exception:
                return None
            items = list(getattr(pg.get("layers"), "items", []) or [])
            if 0 <= idx < len(items):
                return items[idx]
        except Exception:
            pass
        return None

    def _krkr_apply_layopt(ly, tag):
        """Apply visibility, opacity, geometry, and frame options from a KAG tag."""
        if ly is None:
            return False
        for dst, src, cast in (("left", "left", int), ("top", "top", int),
                               ("width", "width", int),
                               ("height", "height", int),
                               ("marginL", "marginl", int),
                               ("marginT", "margint", int),
                               ("marginR", "marginr", int),
                               ("marginB", "marginb", int),
                               ("opacity", "opacity", int),
                               ("frameOpacity", "opacity", int),
                               ("frameColor", "color", int)):
            v = tag.get(src)
            if v is None or v == "":
                continue
            try:
                ly.set(dst, cast(v))
            except Exception:
                pass
        if tag.get("visible") is not None:
            try:
                ly.set("visible", str(tag.get("visible")).lower()
                       not in ("false", "0", ""))
            except Exception:
                pass
        if tag.get("frame") is not None:
            try:
                ly.set("frameGraphic", str(tag.get("frame") or ""))
            except Exception:
                pass
        return True

    def krkr_tag_hook(tag):
        try:
            name = str(tag.get("tagname") or "")
        except Exception:
            return
        be = krkr_state.get("backend")
        if be is None:
            return
        try:
            if KRKR_TAG_LOG_LIMIT[0] > 0:
                KRKR_TAG_LOG_LIMIT[0] -= 1
                be.log("TAG %s %r" % (name, sorted(tag.keys())))
        except Exception:
            pass

        if name == "layopt":
            # Mirror layer options in the compatibility renderer.
            try:
                ly = _krkr_find_layer_for_tag(tag)
                _krkr_apply_layopt(ly, tag)
                be.log("TAG layopt applied %r visible=%r" % (
                    ly.get("_name") if ly is not None else None,
                    ly.get("visible") if ly is not None else None))
            except Exception:
                pass
        elif name == "mapdisable":
            be.disable_layer_map(_krkr_find_layer_for_tag(tag))

    def krkr_kag_call(method, args=None):
        """Call a TJS method on the active KAG window."""
        try:
            kag = krkr_state.get("kag")
            interp = krkr_state.get("interp")
            if kag is None or interp is None:
                return None
            fn = kag.get(method)
            if not hasattr(fn, "call"):
                return None
            return fn.call(interp, kag, list(args or []))
        except Exception as e:
            be = krkr_state.get("backend")
            try:
                if be is not None:
                    be.log("kag_call %s EXC %r" % (method, e))
            except Exception:
                pass
            return None

    def krkr_can_save():
        return bool(krkr_kag_call("canStore"))

    def krkr_can_load():
        return bool(krkr_kag_call("canRestore"))

    def krkr_save_slot(num):
        return krkr_can_save() and bool(krkr_kag_call("saveBookMark", [int(num)]))

    def _krkr_wrap_bookmark_load(interp, kag, backend):
        from rpkrkr.tjs.interp import NativeFunction, TjsObject

        original = kag.get("loadBookMarkFromFile") if kag is not None else None
        if not hasattr(original, "call"):
            return

        def load(this, args):
            result = original.call(interp, this, args)
            if not result:
                return result
            _krkr_reset_runtime_prefetch()
            krkr_cancel_right_click()
            co = this.get("conductor")
            krkr_state["conductor"] = co
            krkr_state["timer"] = co.get("timer")
            krkr_state["next_fire"] = 0.0
            backend.stop_movie()
            backend.root.cancel_transition()
            backend.transition_request = None
            backend.transition_layer = None
            backend.transition_src = None
            backend.suppress_trans = False
            co.set("waitUntil", TjsObject())
            co.get("timeOutTimer").set("enabled", False)
            this.set("clickWaiting", False)
            renpy.redraw(backend.root, 0)
            interp.plugins.bind_kag(this, tolerate_conflicts=True)
            interp.plugins.emit("restore")
            return result

        kag.set("loadBookMarkFromFile", NativeFunction("loadBookMarkFromFile", load))

    def krkr_load_slot(num):
        return krkr_can_load() and bool(krkr_kag_call("loadBookMark", [int(num)]))

    def krkr_request_bookmark(mode, num):
        # Read KAG's slot state when the button is clicked.
        confirm = Function(krkr_select_bookmark, mode, num)
        if mode == "save":
            if not krkr_can_save():
                return
            if not any(slot == num and occupied for slot, _, _, occupied in krkr_slot_info()):
                krkr_select_bookmark(mode, num)
                return
            title = krkr_ui_translate(_("Overwrite Save"))
            message = krkr_ui_translate(_("Replace the existing save in slot %02d?")) % (num + 1)
        else:
            if not krkr_can_load():
                return
            title = krkr_ui_translate(_("Load Save"))
            message = krkr_ui_translate(_("Load slot %02d? Unsaved progress will be lost.")) % (num + 1)

        Confirm(message, confirm, screen="krkr_bookmark_confirm", title=title)()

    def krkr_select_bookmark(mode, num):
        # A screen Function must return None to keep call screen krkr_view alive.
        if mode == "save":
            if krkr_save_slot(num):
                renpy.hide_screen("save")
            else:
                krkr_ui_notify(_("Could not save progress."))
        elif krkr_load_slot(num):
            renpy.hide_screen("load")
        else:
            krkr_ui_notify(_("Could not load this save."))

    #: KAG preferences exposed by the compatibility menu.
    KRKR_SETTING_KEYS = (
        "userChSpeed",          # Milliseconds per character.
        "autoModeLineWait",     # Auto-mode delay between lines.
        "autoModePageWait",     # Auto-mode delay between pages.
    )

    def krkr_right_click_bound_to_game():
        from rpkrkr.tjs.interp import to_bool

        kag = krkr_state.get("kag")
        if kag is None:
            return False
        history = kag.get("historyLayer")
        if history and to_bool(history.get("visible")):
            return True
        if not hasattr(kag.get("onPrimaryRightClick"), "call"):
            return False
        # Enabled KAG right-click defaults to toggling the message layer.
        enabled = kag.get("rightClickEnabled")
        return (enabled is None or to_bool(enabled)
                or bool(getattr(kag.get("rightClickHook"), "items", ())))

    def krkr_can_right_click():
        backend = krkr_state.get("backend")
        # KAG labels and window menu entries are defined by each game.
        return backend is not None and backend.video is None

    _KRKR_DOUBLE_CLICK_MS = 350

    def krkr_close_right_click_menu():
        from time import monotonic

        if monotonic() >= krkr_state.get("right_click_close_after", 0):
            renpy.hide_screen("krkr_menu")
            renpy.restart_interaction()

    def _krkr_show_right_click_menu():
        if renpy.get_screen("krkr_menu"):
            krkr_close_right_click_menu()
        else:
            from time import monotonic

            # A second release in the same gesture must not close the panel.
            krkr_state["right_click_close_after"] = monotonic() + _KRKR_DOUBLE_CLICK_MS / 1000.0
            renpy.show_screen("krkr_menu")
            renpy.restart_interaction()

    def krkr_cancel_right_click():
        if "right_click_pending" in krkr_state:
            del krkr_state["right_click_pending"]

    def krkr_finish_right_click():
        pending = krkr_state.get("right_click_pending")
        if pending is not None:
            pending[2]()

    def _krkr_right_click_context():
        conductor = krkr_active_conductor()
        parser = conductor.get("_parser") if conductor is not None else None
        return (krkr_state.get("backend"), conductor,
                parser.storage_name if parser else None, parser.label if parser else None)

    def krkr_right_click(deliver_input=None, *, native_bound=False):
        """Give a single click to the game and reserve a pair for the compatibility menu."""
        from time import monotonic

        backend = krkr_state.get("backend")
        if not krkr_can_right_click():
            krkr_cancel_right_click()
            if deliver_input is not None:
                deliver_input()
            return
        kag_bound = krkr_right_click_bound_to_game()
        if not (kag_bound or native_bound):
            krkr_cancel_right_click()
            _krkr_show_right_click_menu()
            return

        now = monotonic()
        context = _krkr_right_click_context()
        previous = krkr_state.get("right_click_pending")
        if previous is not None:
            deadline, prior_context, deliver_previous = previous
            if now <= deadline and prior_context == context:
                krkr_cancel_right_click()
                _krkr_show_right_click_menu()
                return
            deliver_previous()
            context = _krkr_right_click_context()

        def deliver_single():
            if krkr_state.get("right_click_pending") is not pending:
                return
            krkr_cancel_right_click()
            if backend.video is not None:
                return
            if context == _krkr_right_click_context() and not (renpy.get_screen("krkr_menu")
                                                               or renpy.get_screen("krkr_window_menu")):
                handled = deliver_input is not None and deliver_input()
                if kag_bound and not handled:
                    krkr_kag_call("onPrimaryRightClick")
                renpy.restart_interaction()

        pending = (now + _KRKR_DOUBLE_CLICK_MS / 1000, context, deliver_single)
        krkr_state["right_click_pending"] = pending
        backend.schedule(_KRKR_DOUBLE_CLICK_MS, deliver_single)

    def krkr_settings():
        """Return the current KAG preferences."""
        out = {}
        kag = krkr_state.get("kag")
        if kag is None:
            return out
        for key in KRKR_SETTING_KEYS:
            try:
                out[key] = int(kag.get(key) or 0)
            except Exception:
                pass
        return out

    def krkr_set_setting(key, value):
        """Set a supported preference and let KAG persist it."""
        kag = krkr_state.get("kag")
        if kag is None:
            return False
        try:
            kag.set(key, int(value))
        except Exception:
            return False
        krkr_kag_call("saveSystemVariables")
        return True

    def krkr_can_show_history():
        from rpkrkr.tjs.interp import to_bool

        kag = krkr_state.get("kag")
        return bool(kag and kag.get("historyLayer") and to_bool(kag.get("historyEnabled")))

    def krkr_history_entries():
        from rpkrkr.kag.native_kag import history_lines

        kag = krkr_state.get("kag")
        interp = krkr_state.get("interp")
        if kag is None or interp is None or not krkr_can_show_history():
            return ()
        try:
            return history_lines(interp, kag.get("historyLayer"))
        except Exception as exc:
            krkr_state["backend"].log("HistoryLayer read failed: %r" % (exc,))
            return ()

    def krkr_history_clear():
        kag = krkr_state.get("kag")
        if not krkr_can_show_history():
            return
        history = kag.get("historyLayer")
        clear = history.get("clear")
        if hasattr(clear, "call"):
            clear.call(krkr_state["interp"], history, [])

    def krkr_slot_info():
        """Return slot number, title, date and occupancy for the bookmark menu."""
        from rpkrkr.tjs.interp import TjsObject, to_int, to_str

        kag = krkr_state.get("kag")
        if kag is None:
            return []
        names, dates = kag.get("bookMarkNames"), kag.get("bookMarkDates")
        if not isinstance(names, TjsObject) or not isinstance(dates, TjsObject):
            return []
        slots = []
        for num in range(to_int(kag.get("numBookMarks"))):
            date = to_str(dates.get(num))
            slots.append((num, to_str(names.get(num)) if date else "", date, bool(date)))
        return slots

    # Disable interaction-based autosaves because the compatibility runtime ticks frequently.
    config.autosave_frequency = None

    if KRKR_AVAILABLE:
        try:
            renpy.music.register_channel(
                "krkrmovie", mixer="sfx", loop=False, movie=True)
        except Exception:
            pass


init 999 python:
    # Hand-installed KRKR projects may have no generated launch settings.
    def _krkr_apply_screen_size():
        if not KRKR_AVAILABLE or "krkr_project_launch_settings" in globals():
            return
        _, (sw, sh) = krkr_launch_settings(fallback_size=(config.screen_width, config.screen_height))
        if sw >= 320 and sh >= 240:
            config.screen_width = sw
            config.screen_height = sh

    _krkr_apply_screen_size()
    del _krkr_apply_screen_size
