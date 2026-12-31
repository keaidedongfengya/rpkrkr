"""Attach the bundled Ruffle Web player to the Ren'Py Cocoa window."""

import json
from pathlib import Path
import sys
from collections import deque


def macos_player(gamedir):
    if not gamedir:
        return None
    root = Path(gamedir) / "rpkrkr_ruffle"
    assets = root / "web"
    modules = root / "macos-python"
    if not (assets / "native.html").is_file() or not modules.is_dir():
        return None
    if str(modules) not in sys.path:
        sys.path.insert(0, str(modules))
    try:
        import AppKit
        import Foundation as F
        import WebKit
        import objc
    except (ImportError, OSError):
        return None
    app = AppKit.NSApplication.sharedApplication()
    window = app.keyWindow() or app.mainWindow()
    if window is None:
        return None
    return _host_factory(assets, window.contentView(), F, WebKit, objc)


_HOST_CLASS = None


def _host_factory(assets, parent, F, WebKit, objc):
    global _HOST_CLASS
    if _HOST_CLASS is None:
        protocols = [objc.protocolNamed(name) for name in
                     ("WKURLSchemeHandler", "WKScriptMessageHandler", "WKNavigationDelegate")]

        class RPKRRuffleMacHost(F.NSObject, protocols=protocols):
            @objc.python_method
            def open(self, assets, parent, arguments):
                self.assets, self.parent, self.arguments = assets, parent, arguments
                self.events = deque()
                self.geometry = None
                self.playing = self.ready = False
                config = WebKit.WKWebViewConfiguration.alloc().init()
                config.setMediaTypesRequiringUserActionForPlayback_(0)
                config.setWebsiteDataStore_(WebKit.WKWebsiteDataStore.nonPersistentDataStore())
                config.setURLSchemeHandler_forURLScheme_(self, "rpkrkr-ruffle")
                config.userContentController().addScriptMessageHandler_name_(self, "rpkrkrFlash")
                self.web = WebKit.WKWebView.alloc().initWithFrame_configuration_(F.NSMakeRect(0, 0, 0, 0), config)
                self.web.setNavigationDelegate_(self)
                self.web.setHidden_(True)
                parent.addSubview_(self.web)
                url = F.NSURL.URLWithString_("rpkrkr-ruffle://player/native.html")
                self.web.loadRequest_(F.NSURLRequest.requestWithURL_(url))

            @objc.python_method
            def play(self, enabled):
                self.playing = enabled
                if self.ready:
                    value = "true" if enabled else "false"
                    self.web.evaluateJavaScript_completionHandler_(f"window.rpkrkrNative.play({value})", None)

            @objc.python_method
            def position(self, *geometry):
                self.geometry = geometry
                self.size = None
                self._resize()

            @objc.python_method
            def _resize(self):
                if self.geometry is None:
                    return
                size = self.parent.bounds().size
                if (size.width, size.height) == self.size:
                    return
                self.size = (size.width, size.height)
                x, y, w, h, vw, vh, visible = self.geometry
                scale = min(size.width / max(1, vw), size.height / max(1, vh))
                left = (size.width - vw * scale) / 2 + x * scale
                top = (size.height - vh * scale) / 2 + y * scale
                height = max(0, h * scale)
                bottom = top if self.parent.isFlipped() else size.height - top - height
                self.web.setFrame_(F.NSMakeRect(left, bottom, max(0, w * scale), height))
                self.web.setHidden_(not (visible and w > 0 and h > 0 and scale > 0))

            @objc.python_method
            def poll(self):
                self._resize()
                return self.events.popleft() if self.events else None

            @objc.python_method
            def close(self):
                self.ready = False
                self.web.configuration().userContentController().removeScriptMessageHandlerForName_("rpkrkrFlash")
                self.web.setNavigationDelegate_(None)
                self.web.stopLoading()
                self.web.removeFromSuperview()
                self.web = None

            def webView_didFinishNavigation_(self, view, navigation):
                if self.ready:
                    return
                self.ready = True
                view.evaluateJavaScript_completionHandler_(
                    "window.rpkrkrNative.open(..." + self.arguments + ")", None)
                self.arguments = None
                self.play(self.playing)

            def webView_didFailProvisionalNavigation_withError_(self, view, navigation, error):
                self.events.append(json.dumps(["error", str(error.localizedDescription())]))

            def webViewWebContentProcessDidTerminate_(self, view):
                self.events.append('["error","The macOS WebView closed"]')

            def webView_decidePolicyForNavigationAction_decisionHandler_(self, view, action, decision):
                decision(int(action.request().URL().scheme() == "rpkrkr-ruffle"))

            def userContentController_didReceiveScriptMessage_(self, controller, message):
                if message.frameInfo().isMainFrame():
                    self.events.append(json.dumps(list(message.body())))

            def webView_startURLSchemeTask_(self, view, task):
                url = task.request().URL()
                name = str(url.lastPathComponent())
                mime = {".html": "text/html", ".js": "text/javascript", ".wasm": "application/wasm"}
                content_type = mime.get(Path(name).suffix)
                data = F.NSData.dataWithContentsOfFile_(str(self.assets / name)) if content_type else None
                if data is None:
                    error = F.NSError.errorWithDomain_code_userInfo_(F.NSURLErrorDomain, -1100, None)
                    task.didFailWithError_(error)
                    return
                headers = {"Content-Type": content_type, "Access-Control-Allow-Origin": "*"}
                response = F.NSHTTPURLResponse.alloc().initWithURL_statusCode_HTTPVersion_headerFields_(
                    url, 200, "HTTP/1.1", headers)
                task.didReceiveResponse_(response)
                task.didReceiveData_(data)
                task.didFinish()

            def webView_stopURLSchemeTask_(self, view, task):
                pass

        _HOST_CLASS = RPKRRuffleMacHost

    def create(arguments):
        host = _HOST_CLASS.alloc().init()
        try:
            host.open(assets, parent, arguments)
        except objc.error as error:
            raise OSError(str(error)) from error
        return host

    return create
