@import WebKit;

@interface RPKRRuffle : NSObject <WKURLSchemeHandler, WKScriptMessageHandler, WKNavigationDelegate>
@property (nonatomic, copy) NSString *assets;
@property (nonatomic, copy) NSString *arguments;
@property (nonatomic, strong) WKWebView *web;
@property (nonatomic, strong) NSMutableArray<NSString *> *events;
@property (nonatomic) BOOL active, ready, playing;
@end

@implementation RPKRRuffle

- (instancetype)initWithAssets:(NSString *)assets arguments:(NSString *)arguments {
    self = [super init];
    if (!self) return nil;
    self.assets = assets;
    self.arguments = arguments;
    self.events = [NSMutableArray array];
    self.active = YES;
    dispatch_async(dispatch_get_main_queue(), ^{ [self createView]; });
    return self;
}

- (UIView *)gameView {
    for (UIScene *scene in UIApplication.sharedApplication.connectedScenes) {
        if (![scene isKindOfClass:UIWindowScene.class]) continue;
        for (UIWindow *window in ((UIWindowScene *)scene).windows) {
            if (window.isKeyWindow) return window.rootViewController.view;
        }
    }
    return nil;
}

- (void)createView {
    if (!self.active) return;
    UIView *parent = [self gameView];
    if (!parent) {
        [self push:@[@"error", @"Cannot find the iOS game view"]];
        return;
    }

    WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
    config.allowsInlineMediaPlayback = YES;
    config.mediaTypesRequiringUserActionForPlayback = WKAudiovisualMediaTypeNone;
    config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
    [config setURLSchemeHandler:self forURLScheme:@"rpkrkr-ruffle"];
    [config.userContentController addScriptMessageHandler:self name:@"rpkrkrFlash"];
    self.web = [[WKWebView alloc] initWithFrame:CGRectZero configuration:config];
    self.web.navigationDelegate = self;
    self.web.scrollView.scrollEnabled = NO;
    self.web.hidden = YES;
    [parent addSubview:self.web];
    NSURL *url = [NSURL URLWithString:@"rpkrkr-ruffle://player/native.html"];
    [self.web loadRequest:[NSURLRequest requestWithURL:url]];
}

- (void)play:(BOOL)playing {
    dispatch_async(dispatch_get_main_queue(), ^{
        self.playing = playing;
        if (self.ready) [self updatePlayState];
    });
}

- (void)updatePlayState {
    NSString *script = self.playing ? @"window.rpkrkrNative.play(true)" : @"window.rpkrkrNative.play(false)";
    [self.web evaluateJavaScript:script completionHandler:nil];
}

- (void)positionX:(int)x y:(int)y width:(int)width height:(int)height
     viewportWidth:(int)vw viewportHeight:(int)vh visible:(BOOL)visible {
    dispatch_async(dispatch_get_main_queue(), ^{
        UIView *parent = [self gameView];
        if (!self.web || !parent) return;
        if (self.web.superview != parent) [parent addSubview:self.web];
        CGSize size = parent.bounds.size;
        CGFloat scale = MIN(size.width / MAX(1, vw), size.height / MAX(1, vh));
        self.web.frame = CGRectMake((size.width - vw * scale) / 2 + x * scale,
                                    (size.height - vh * scale) / 2 + y * scale,
                                    MAX(0, width * scale), MAX(0, height * scale));
        self.web.hidden = !(visible && width > 0 && height > 0 && scale > 0);
    });
}

- (void)close {
    dispatch_async(dispatch_get_main_queue(), ^{
        self.active = NO;
        self.ready = NO;
        [self.web.configuration.userContentController removeScriptMessageHandlerForName:@"rpkrkrFlash"];
        [self.web stopLoading];
        [self.web removeFromSuperview];
        self.web = nil;
        self.arguments = nil;
    });
}

- (void)push:(NSArray *)event {
    NSData *data = [NSJSONSerialization dataWithJSONObject:event options:0 error:NULL];
    if (!data) return;
    NSString *message = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    @synchronized (self.events) { [self.events addObject:message]; }
}

- (NSString *)poll {
    @synchronized (self.events) {
        NSString *message = self.events.firstObject;
        if (message) [self.events removeObjectAtIndex:0];
        return message ?: @"";
    }
}

- (void)userContentController:(WKUserContentController *)controller didReceiveScriptMessage:(WKScriptMessage *)message {
    if (self.active && message.frameInfo.mainFrame && [message.body isKindOfClass:NSArray.class])
        [self push:message.body];
}

- (void)webView:(WKWebView *)view didFinishNavigation:(WKNavigation *)navigation {
    if (!self.active || self.ready) return;
    self.ready = YES;
    NSString *script = [NSString stringWithFormat:@"window.rpkrkrNative.open(...%@)", self.arguments];
    [view evaluateJavaScript:script completionHandler:^(id result, NSError *error) {
        if (error && self.active) [self push:@[@"error", error.localizedDescription]];
    }];
    self.arguments = nil;
    [self updatePlayState];
}

- (void)webView:(WKWebView *)view decidePolicyForNavigationAction:(WKNavigationAction *)action
     decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    BOOL local = [action.request.URL.scheme isEqualToString:@"rpkrkr-ruffle"];
    decisionHandler(local ? WKNavigationActionPolicyAllow : WKNavigationActionPolicyCancel);
}

- (void)webView:(WKWebView *)view didFailProvisionalNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    if (self.active) [self push:@[@"error", error.localizedDescription]];
}

- (void)webViewWebContentProcessDidTerminate:(WKWebView *)webView {
    if (self.active) [self push:@[@"error", @"The iOS WebView closed"]];
}

- (void)webView:(WKWebView *)view startURLSchemeTask:(id<WKURLSchemeTask>)task {
    NSURL *url = task.request.URL;
    NSString *name = url.lastPathComponent;
    NSSet *extensions = [NSSet setWithArray:@[@"html", @"js", @"wasm"]];
    NSData *data = nil;
    if ([url.host isEqualToString:@"player"] && [extensions containsObject:name.pathExtension])
        data = [NSData dataWithContentsOfFile:[self.assets stringByAppendingPathComponent:name]];
    if (!data) {
        [task didFailWithError:[NSError errorWithDomain:NSURLErrorDomain code:NSURLErrorFileDoesNotExist userInfo:nil]];
        return;
    }
    NSDictionary *types = @{@"js": @"text/javascript", @"wasm": @"application/wasm", @"html": @"text/html"};
    NSDictionary *headers = @{@"Content-Type": types[name.pathExtension], @"Access-Control-Allow-Origin": @"*"};
    NSHTTPURLResponse *response = [[NSHTTPURLResponse alloc] initWithURL:url statusCode:200 HTTPVersion:@"HTTP/1.1"
                                                           headerFields:headers];
    [task didReceiveResponse:response];
    [task didReceiveData:data];
    [task didFinish];
}

- (void)webView:(WKWebView *)view stopURLSchemeTask:(id<WKURLSchemeTask>)task {}

@end
