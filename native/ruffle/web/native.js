(() => {
    function emit(event) {
        if (window.rpkrkrHost) window.rpkrkrHost.emit(JSON.stringify(event));
        else if (window.webkit) window.webkit.messageHandlers.rpkrkrFlash.postMessage(event);
        else window.chrome.webview.postMessage(event);
    }

    let player;
    let ready = false;
    let playing = false;
    window.rpkrkrNative = {
        async open(base64, filename, parameters) {
            try {
                const element = RufflePlayer.newest().createPlayer();
                document.body.appendChild(element);
                player = element.ruffle(1);
                player.addFSCommandHandler((command, args) => emit(["command", command, args]));
                const data = Uint8Array.from(atob(base64), c => c.charCodeAt(0));
                await player.load({data, swfFileName: filename, parameters, autoplay: "off", allowScriptAccess: true,
                                   splashScreen: false});
                if (window.rpkrkrHost?.offscreen) {
                    // A software adapter is expected offscreen. Ruffle's UI
                    // would put a modal over the SWF on the first mouse move.
                    const notice = element.shadowRoot?.getElementById("hardware-acceleration-modal");
                    notice?.style.setProperty("display", "none", "important");
                }
                ready = true;
                if (playing) player.resume();
                if (window.rpkrkrHost?.offscreen) emit(["ready"]);
            } catch (error) {
                emit(["error", String(error)]);
            }
        },
        play(value) {
            playing = value;
            if (!ready) return;
            if (value) player.resume();
            else player.suspend();
        },
    };
})();
