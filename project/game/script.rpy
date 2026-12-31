define e = Character("Eileen")


# Use the KiriKiri title screen when the project's own runtime starts.
label main_menu:
    return


label after_load:
    # Reboot KAG if the restored Ren'Py state has no live KiriKiri runtime.
    if not krkr_state.get("booted"):
        $ krkr_state.clear()
        jump start
    return


screen krkr_starting():
    add Solid("#20242c")
    text krkr_ui_translate(_("Starting…")) substitute False style "krkr_ui_text" color "#ffffff" size 24 align (0.5, 0.5)


screen krkr_start_failed():
    modal True
    use krkr_ui_panel(krkr_ui_translate(_("Startup Failed")), Return(), width=450, close_label=krkr_ui_translate(_("Close"))):
        text krkr_ui_translate(_("The KRKR compatibility layer could not start. See log.txt for details.")):
            substitute False
            style "krkr_ui_text"
            size krkr_ui_px(16)


label start:

    if KRKR_AVAILABLE:
        show screen krkr_starting
        $ renpy.pause(0)
        $ krkr_ready = krkr_boot()
        hide screen krkr_starting
        if not krkr_ready:
            call screen krkr_start_failed
            return

        call screen krkr_view
        return

    $ renpy.write_log("KRKR: No startup script found in game/krkr.")
    call screen krkr_start_failed
    return
