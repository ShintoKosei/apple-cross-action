# SPDX-License-Identifier: Apache-2.0
"""Turnkey zero-Xcode Mini-Program & Hybrid WebView packager for iOS (.ipa/.tipa) & macOS (.dmg).

Supports three Clean-Room engines with zero proprietary SDKs committed to this repo:
  - `webview`: Frontend dist/ (Taro H5 / uni-app H5 / Vite / Vue / React / PWA) ->
    native UIKit+WKWebView iOS .ipa/.tipa + optional AppKit+WKWebView macOS .dmg.
  - `finclip`: User-supplied FinApplet.xcframework -> native iOS WeChat Mini-Program .ipa.
  - `uniapp`:  User-supplied DCloud App-iOS-SDK + HBuilderX www/ -> offline iOS .ipa
               (uses Objective-C runtime dispatch so no proprietary headers are required).

All iOS host templates implement `AppleCrossSceneDelegate` (UIWindowSceneDelegate)
alongside legacy `self.window` fallback for iOS 16 through iOS 27.2.1+.
"""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from pathlib import Path
from typing import Mapping

from src.common import (
    download_file,
    get_bool_input,
    get_input,
    get_work_dir,
    log_info,
    mask_secret,
    register_scrub_path,
    run_cmd,
    set_github_output,
    which_linux_tool,
)
from src.package_ios import package_ios

_DEFAULT_SCENE_DELEGATE = "AppleCrossSceneDelegate"


def _escape_objc_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "")


def render_webview_ios_main_m(*, respect_safe_area: bool = False) -> str:
    inset_behavior = (
        "UIScrollViewContentInsetAdjustmentAutomatic"
        if respect_safe_area
        else "UIScrollViewContentInsetAdjustmentNever"
    )
    return f"""// Auto-generated Clean-Room iOS WKWebView host (AppleCrossSceneDelegate, iOS 16-27+)
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>
#import <WebKit/WebKit.h>

static NSString *AppleCrossMimeTypeForPath(NSString *path) {{
    static NSDictionary<NSString *, NSString *> *mimeMap = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{{
        mimeMap = @{{
            @"html": @"text/html; charset=utf-8",
            @"htm": @"text/html; charset=utf-8",
            @"js": @"application/javascript; charset=utf-8",
            @"mjs": @"application/javascript; charset=utf-8",
            @"css": @"text/css; charset=utf-8",
            @"json": @"application/json; charset=utf-8",
            @"wasm": @"application/wasm",
            @"svg": @"image/svg+xml",
            @"png": @"image/png",
            @"jpg": @"image/jpeg",
            @"jpeg": @"image/jpeg",
            @"webp": @"image/webp",
            @"ico": @"image/x-icon",
            @"woff2": @"font/woff2",
            @"ttf": @"font/ttf",
            @"mp3": @"audio/mpeg",
            @"mp4": @"video/mp4",
        }};
    }});
    NSString *ext = path.pathExtension.lowercaseString;
    return mimeMap[ext] ?: @"application/octet-stream";
}}

@interface AppleCrossSchemeHandler : NSObject <WKURLSchemeHandler>
@property (nonatomic, copy) NSString *wwwRoot;
@end

@implementation AppleCrossSchemeHandler
- (void)webView:(WKWebView *)webView startURLSchemeTask:(id<WKURLSchemeTask>)task {{
    NSURL *url = task.request.URL;
    NSString *relPath = url.path ?: @"/";
    if ([relPath hasPrefix:@"/"]) relPath = [relPath substringFromIndex:1];
    if (relPath.length == 0) relPath = @"index.html";
    NSString *root = [self.wwwRoot stringByStandardizingPath];
    NSString *candidate = [[root stringByAppendingPathComponent:relPath] stringByStandardizingPath];
    if (![candidate hasPrefix:root]) {{
        NSError *err = [NSError errorWithDomain:NSURLErrorDomain code:NSURLErrorNoPermissionsToReadFile userInfo:nil];
        [task didFailWithError:err];
        return;
    }}
    NSFileManager *fm = [NSFileManager defaultManager];
    BOOL isDir = NO;
    if (![fm fileExistsAtPath:candidate isDirectory:&isDir] || isDir) {{
        if (relPath.pathExtension.length == 0) {{
            candidate = [root stringByAppendingPathComponent:@"index.html"];
        }}
    }}
    NSData *data = [NSData dataWithContentsOfFile:candidate];
    if (!data) {{
        NSHTTPURLResponse *resp = [[NSHTTPURLResponse alloc] initWithURL:url statusCode:404 HTTPVersion:@"HTTP/1.1" headerFields:@{{@"Content-Type": @"text/plain"}}];
        [task didReceiveResponse:resp];
        [task didReceiveData:[@"Not Found" dataUsingEncoding:NSUTF8StringEncoding]];
        [task didFinish];
        return;
    }}
    NSString *mime = AppleCrossMimeTypeForPath(candidate);
    NSHTTPURLResponse *resp = [[NSHTTPURLResponse alloc] initWithURL:url statusCode:200 HTTPVersion:@"HTTP/1.1" headerFields:@{{
        @"Content-Type": mime,
        @"Content-Length": [NSString stringWithFormat:@"%lu", (unsigned long)data.length],
        @"Cache-Control": @"no-cache",
    }}];
    [task didReceiveResponse:resp];
    [task didReceiveData:data];
    [task didFinish];
}}
- (void)webView:(WKWebView *)webView stopURLSchemeTask:(id<WKURLSchemeTask>)task {{ (void)webView; (void)task; }}
@end

static NSString *AppleCrossBridgeJS(void) {{
    return @"(function(){{"
        "if(window.AppleCross)return;"
        "var pending={{}},seq=0;"
        "window.__acResolve=function(id,ok,val){{var p=pending[id];if(!p)return;delete pending[id];ok?p.r(val):p.j(new Error(val));}};"
        "function call(op,payload){{return new Promise(function(r,j){{var id=++seq;pending[id]={{r:r,j:j}};window.webkit.messageHandlers.appleCross.postMessage({{id:id,op:op,payload:payload||{{}}}});}});}}"
        "window.AppleCross={{"
        "getPlatformInfo:function(){{return call('getPlatformInfo');}},"
        "haptic:function(style){{return call('haptic',{{style:style||'light'}});}},"
        "getClipboard:function(){{return call('getClipboard');}},"
        "setClipboard:function(text){{return call('setClipboard',{{text:String(text||'')}});}},"
        "share:function(opts){{return call('share',opts||{{}});}},"
        "openExternal:function(url){{return call('openExternal',{{url:String(url||'')}});}},"
        "setStatusBar:function(opts){{return call('setStatusBar',opts||{{}});}}"
        "}};"
        "}})();";
}}

@interface AppleCrossViewController : UIViewController <WKScriptMessageHandler>
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, assign) UIStatusBarStyle preferredStyle;
@property (nonatomic, assign) BOOL hideStatusBar;
@end

@implementation AppleCrossViewController
- (void)viewDidLoad {{
    [super viewDidLoad];
    self.view.backgroundColor = [UIColor systemBackgroundColor];
    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    NSString *wwwRoot = [[NSBundle mainBundle].resourcePath stringByAppendingPathComponent:@"www"];
    AppleCrossSchemeHandler *handler = [[AppleCrossSchemeHandler alloc] init];
    handler.wwwRoot = wwwRoot;
    [cfg setURLSchemeHandler:handler forURLScheme:@"app"];
    WKUserScript *script = [[WKUserScript alloc] initWithSource:AppleCrossBridgeJS()
                                                  injectionTime:WKUserScriptInjectionTimeAtDocumentStart
                                               forMainFrameOnly:YES];
    [cfg.userContentController addUserScript:script];
    [cfg.userContentController addScriptMessageHandler:self name:@"appleCross"];
    self.webView = [[WKWebView alloc] initWithFrame:self.view.bounds configuration:cfg];
    self.webView.autoresizingMask = UIViewAutoresizingFlexibleWidth | UIViewAutoresizingFlexibleHeight;
    self.webView.scrollView.contentInsetAdjustmentBehavior = {inset_behavior};
    self.webView.backgroundColor = [UIColor systemBackgroundColor];
    [self.view addSubview:self.webView];
    [self.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:@"app://localhost/index.html"]]];
}}
- (UIStatusBarStyle)preferredStatusBarStyle {{ return self.preferredStyle; }}
- (BOOL)prefersStatusBarHidden {{ return self.hideStatusBar; }}
- (void)replyId:(NSNumber *)reqId ok:(BOOL)ok json:(NSString *)jsonExpr {{
    NSString *js = [NSString stringWithFormat:@"window.__acResolve(%@,%@,%@);", reqId, ok ? @"true" : @"false", jsonExpr ?: @"null"];
    dispatch_async(dispatch_get_main_queue(), ^{{ [self.webView evaluateJavaScript:js completionHandler:nil]; }});
}}
- (void)userContentController:(WKUserContentController *)ucc didReceiveScriptMessage:(WKScriptMessage *)msg {{
    (void)ucc;
    if (![msg.body isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *body = (NSDictionary *)msg.body;
    NSNumber *reqId = body[@"id"] ?: @0;
    NSString *op = body[@"op"] ?: @"";
    NSDictionary *payload = [body[@"payload"] isKindOfClass:[NSDictionary class]] ? body[@"payload"] : @{{}};
    if ([op isEqualToString:@"getPlatformInfo"]) {{
        UIDevice *dev = [UIDevice currentDevice];
        NSDictionary *info = @{{@"os": @"ios", @"systemVersion": dev.systemVersion ?: @"", @"model": dev.model ?: @""}};
        NSData *jd = [NSJSONSerialization dataWithJSONObject:info options:0 error:nil];
        [self replyId:reqId ok:YES json:[[NSString alloc] initWithData:jd encoding:NSUTF8StringEncoding]];
    }} else if ([op isEqualToString:@"haptic"]) {{
        UIImpactFeedbackGenerator *gen = [[UIImpactFeedbackGenerator alloc] initWithStyle:UIImpactFeedbackStyleLight];
        [gen impactOccurred];
        [self replyId:reqId ok:YES json:@"true"];
    }} else if ([op isEqualToString:@"getClipboard"]) {{
        NSString *s = [UIPasteboard generalPasteboard].string ?: @"";
        NSData *jd = [NSJSONSerialization dataWithJSONObject:@[s] options:0 error:nil];
        NSString *arr = [[NSString alloc] initWithData:jd encoding:NSUTF8StringEncoding];
        [self replyId:reqId ok:YES json:[arr substringWithRange:NSMakeRange(1, arr.length - 2)]];
    }} else if ([op isEqualToString:@"setClipboard"]) {{
        [UIPasteboard generalPasteboard].string = payload[@"text"] ?: @"";
        [self replyId:reqId ok:YES json:@"true"];
    }} else if ([op isEqualToString:@"share"]) {{
        NSMutableArray *items = [NSMutableArray array];
        if ([payload[@"text"] isKindOfClass:[NSString class]]) [items addObject:payload[@"text"]];
        if ([payload[@"url"] isKindOfClass:[NSString class]]) {{
            NSURL *u = [NSURL URLWithString:payload[@"url"]];
            if (u) [items addObject:u];
        }}
        if (items.count > 0) {{
            UIActivityViewController *vc = [[UIActivityViewController alloc] initWithActivityItems:items applicationActivities:nil];
            [self presentViewController:vc animated:YES completion:nil];
        }}
        [self replyId:reqId ok:YES json:@"true"];
    }} else if ([op isEqualToString:@"openExternal"]) {{
        NSURL *u = [NSURL URLWithString:payload[@"url"] ?: @""];
        if (u) [[UIApplication sharedApplication] openURL:u options:@{{}} completionHandler:nil];
        [self replyId:reqId ok:YES json:@"true"];
    }} else if ([op isEqualToString:@"setStatusBar"]) {{
        NSString *st = payload[@"style"] ?: @"";
        if ([st isEqualToString:@"light"]) self.preferredStyle = UIStatusBarStyleLightContent;
        else if ([st isEqualToString:@"dark"]) self.preferredStyle = UIStatusBarStyleDarkContent;
        if (payload[@"hidden"] != nil) self.hideStatusBar = [payload[@"hidden"] boolValue];
        [self setNeedsStatusBarAppearanceUpdate];
        [self replyId:reqId ok:YES json:@"true"];
    }} else {{
        [self replyId:reqId ok:NO json:@"\\"unsupported op\\""];
    }}
}}
@end

@interface {_DEFAULT_SCENE_DELEGATE} : UIResponder <UIWindowSceneDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation {_DEFAULT_SCENE_DELEGATE}
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session options:(UISceneConnectionOptions *)options {{
    (void)session; (void)options;
    if (![scene isKindOfClass:[UIWindowScene class]]) return;
    UIWindowScene *ws = (UIWindowScene *)scene;
    self.window = [[UIWindow alloc] initWithWindowScene:ws];
    self.window.rootViewController = [[AppleCrossViewController alloc] init];
    [self.window makeKeyAndVisible];
}}
@end

@interface AppleCrossAppDelegate : UIResponder <UIApplicationDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation AppleCrossAppDelegate
- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)launchOptions {{
    (void)application; (void)launchOptions;
    if (@available(iOS 13.0, *)) {{ return YES; }}
    self.window = [[UIWindow alloc] initWithFrame:[UIScreen mainScreen].bounds];
    self.window.rootViewController = [[AppleCrossViewController alloc] init];
    [self.window makeKeyAndVisible];
    return YES;
}}
- (UISceneConfiguration *)application:(UIApplication *)application configurationForConnectingSceneSession:(UISceneSession *)connectingSceneSession options:(UISceneConnectionOptions *)options {{
    (void)application; (void)options;
    UISceneConfiguration *cfg = [[UISceneConfiguration alloc] initWithName:@"Default Configuration" sessionRole:connectingSceneSession.role];
    cfg.delegateClass = [{_DEFAULT_SCENE_DELEGATE} class];
    return cfg;
}}
@end

int main(int argc, char *argv[]) {{
    @autoreleasepool {{
        return UIApplicationMain(argc, argv, nil, NSStringFromClass([AppleCrossAppDelegate class]));
    }}
}}
"""


def render_webview_macos_main_m(*, title: str) -> str:
    safe_title = _escape_objc_str(title)
    return f"""// Auto-generated Clean-Room macOS WKWebView host
#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

static NSString *ACMacMimeType(NSString *path) {{
    NSString *ext = path.pathExtension.lowercaseString;
    if ([ext isEqualToString:@"html"] || [ext isEqualToString:@"htm"]) return @"text/html; charset=utf-8";
    if ([ext isEqualToString:@"js"] || [ext isEqualToString:@"mjs"]) return @"application/javascript; charset=utf-8";
    if ([ext isEqualToString:@"css"]) return @"text/css; charset=utf-8";
    if ([ext isEqualToString:@"json"]) return @"application/json; charset=utf-8";
    if ([ext isEqualToString:@"wasm"]) return @"application/wasm";
    if ([ext isEqualToString:@"svg"]) return @"image/svg+xml";
    if ([ext isEqualToString:@"png"]) return @"image/png";
    return @"application/octet-stream";
}}

@interface ACMacSchemeHandler : NSObject <WKURLSchemeHandler>
@property (nonatomic, copy) NSString *wwwRoot;
@end

@implementation ACMacSchemeHandler
- (void)webView:(WKWebView *)webView startURLSchemeTask:(id<WKURLSchemeTask>)task {{
    (void)webView;
    NSURL *url = task.request.URL;
    NSString *rel = url.path ?: @"/";
    if ([rel hasPrefix:@"/"]) rel = [rel substringFromIndex:1];
    if (rel.length == 0) rel = @"index.html";
    NSString *root = [self.wwwRoot stringByStandardizingPath];
    NSString *cand = [[root stringByAppendingPathComponent:rel] stringByStandardizingPath];
    if (![cand hasPrefix:root]) {{ [task didFailWithError:[NSError errorWithDomain:NSURLErrorDomain code:-1102 userInfo:nil]]; return; }}
    BOOL isDir = NO;
    if (![[NSFileManager defaultManager] fileExistsAtPath:cand isDirectory:&isDir] || isDir) {{
        if (rel.pathExtension.length == 0) cand = [root stringByAppendingPathComponent:@"index.html"];
    }}
    NSData *data = [NSData dataWithContentsOfFile:cand];
    if (!data) {{
        [task didReceiveResponse:[[NSHTTPURLResponse alloc] initWithURL:url statusCode:404 HTTPVersion:@"HTTP/1.1" headerFields:@{{}}]];
        [task didFinish];
        return;
    }}
    NSHTTPURLResponse *resp = [[NSHTTPURLResponse alloc] initWithURL:url statusCode:200 HTTPVersion:@"HTTP/1.1" headerFields:@{{@"Content-Type": ACMacMimeType(cand)}}];
    [task didReceiveResponse:resp];
    [task didReceiveData:data];
    [task didFinish];
}}
- (void)webView:(WKWebView *)webView stopURLSchemeTask:(id<WKURLSchemeTask>)task {{ (void)webView; (void)task; }}
@end

@interface ACMacAppDelegate : NSObject <NSApplicationDelegate>
@property (nonatomic, strong) NSWindow *window;
@property (nonatomic, strong) WKWebView *webView;
@end

@implementation ACMacAppDelegate
- (void)applicationDidFinishLaunching:(NSNotification *)note {{
    (void)note;
    NSMenu *menubar = [[NSMenu alloc] init];
    NSMenuItem *appItem = [[NSMenuItem alloc] init];
    [menubar addItem:appItem];
    NSMenu *appMenu = [[NSMenu alloc] init];
    [appMenu addItemWithTitle:@"Quit" action:@selector(terminate:) keyEquivalent:@"q"];
    appItem.submenu = appMenu;
    NSMenuItem *editItem = [[NSMenuItem alloc] init];
    [menubar addItem:editItem];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"Edit"];
    [editMenu addItemWithTitle:@"Copy" action:@selector(copy:) keyEquivalent:@"c"];
    [editMenu addItemWithTitle:@"Paste" action:@selector(paste:) keyEquivalent:@"v"];
    [editMenu addItemWithTitle:@"Select All" action:@selector(selectAll:) keyEquivalent:@"a"];
    editItem.submenu = editMenu;
    NSApp.mainMenu = menubar;

    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    ACMacSchemeHandler *handler = [[ACMacSchemeHandler alloc] init];
    handler.wwwRoot = [[NSBundle mainBundle].resourcePath stringByAppendingPathComponent:@"www"];
    [cfg setURLSchemeHandler:handler forURLScheme:@"app"];
    NSRect rect = NSMakeRect(0, 0, 1100, 720);
    self.window = [[NSWindow alloc] initWithContentRect:rect
                                              styleMask:(NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable)
                                                backing:NSBackingStoreBuffered
                                                  defer:NO];
    self.window.title = @"{safe_title}";
    self.webView = [[WKWebView alloc] initWithFrame:rect configuration:cfg];
    self.window.contentView = self.webView;
    [self.window center];
    [self.window makeKeyAndOrderFront:nil];
    [self.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:@"app://localhost/index.html"]]];
}}
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {{ (void)sender; return YES; }}
@end

int main(int argc, const char *argv[]) {{
    @autoreleasepool {{
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        ACMacAppDelegate *delegate = [[ACMacAppDelegate alloc] init];
        app.delegate = delegate;
        [app run];
    }}
    return 0;
}}
"""


def render_finclip_main_m(
    *,
    sdk_key: str,
    sdk_secret: str,
    api_server: str,
    applet_id: str,
    crypt_type: str,
    has_offline_zip: bool,
) -> str:
    offline_zip_stmt = (
        'NSString *zipPath = [[NSBundle mainBundle] pathForResource:@"miniapp" ofType:@"zip"]; '
        "if (zipPath) { FATAppletLocalRequest *req = [[FATAppletLocalRequest alloc] init]; "
        "req.appletId = appId; req.zipPath = zipPath; "
        "[[FATClient sharedClient] startLocalAppletWithRequest:req InParentViewController:rootVC "
        "completion:nil closeCompletion:nil]; return; }"
        if has_offline_zip
        else ""
    )
    return f"""// Auto-generated Clean-Room FinClip host (AppleCrossSceneDelegate, iOS 16-27+)
#import <FinApplet/FinApplet.h>
#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>

static void AppleCrossLaunchFinClip(UIViewController *rootVC) {{
    FATStoreConfig *storeConfig = [[FATStoreConfig alloc] init];
    storeConfig.sdkKey = @"{_escape_objc_str(sdk_key)}";
    storeConfig.sdkSecret = @"{_escape_objc_str(sdk_secret)}";
    storeConfig.apiServer = @"{_escape_objc_str(api_server)}";
    storeConfig.cryptType = {"FATApiCryptTypeSM" if crypt_type.upper() == "SM" else "FATApiCryptTypeMD5"};
    FATConfig *config = [FATConfig configWithStoreConfigs:@[storeConfig]];
    [[FATClient sharedClient] initWithConfig:config error:nil];
    NSString *appId = @"{_escape_objc_str(applet_id)}";
    {offline_zip_stmt}
    if (appId.length > 0) {{
        FATAppletRequest *req = [[FATAppletRequest alloc] init];
        req.appletId = appId;
        [[FATClient sharedClient] startAppletWithRequest:req InParentViewController:rootVC completion:nil closeCompletion:nil];
    }}
}}

@interface {_DEFAULT_SCENE_DELEGATE} : UIResponder <UIWindowSceneDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation {_DEFAULT_SCENE_DELEGATE}
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session options:(UISceneConnectionOptions *)options {{
    (void)session; (void)options;
    if (![scene isKindOfClass:[UIWindowScene class]]) return;
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    UIViewController *vc = [[UIViewController alloc] init];
    vc.view.backgroundColor = [UIColor systemBackgroundColor];
    self.window.rootViewController = vc;
    [self.window makeKeyAndVisible];
    AppleCrossLaunchFinClip(vc);
}}
@end

@interface AppleCrossAppDelegate : UIResponder <UIApplicationDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation AppleCrossAppDelegate
- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)launchOptions {{
    (void)application; (void)launchOptions;
    if (@available(iOS 13.0, *)) {{ return YES; }}
    self.window = [[UIWindow alloc] initWithFrame:[UIScreen mainScreen].bounds];
    UIViewController *vc = [[UIViewController alloc] init];
    vc.view.backgroundColor = [UIColor systemBackgroundColor];
    self.window.rootViewController = vc;
    [self.window makeKeyAndVisible];
    AppleCrossLaunchFinClip(vc);
    return YES;
}}
- (UISceneConfiguration *)application:(UIApplication *)application configurationForConnectingSceneSession:(UISceneSession *)connectingSceneSession options:(UISceneConnectionOptions *)options {{
    (void)application; (void)options;
    UISceneConfiguration *cfg = [[UISceneConfiguration alloc] initWithName:@"Default Configuration" sessionRole:connectingSceneSession.role];
    cfg.delegateClass = [{_DEFAULT_SCENE_DELEGATE} class];
    return cfg;
}}
@end

int main(int argc, char *argv[]) {{
    @autoreleasepool {{
        return UIApplicationMain(argc, argv, nil, NSStringFromClass([AppleCrossAppDelegate class]));
    }}
}}
"""


def render_uniapp_main_m() -> str:
    """Clean-Room PDRCore host using Objective-C runtime dispatch (zero proprietary headers)."""
    return f"""// Auto-generated Clean-Room uni-app offline host (AppleCrossSceneDelegate, iOS 16-27+)
#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>
#import <objc/message.h>
#import <objc/runtime.h>

static void AppleCrossBootPDRCore(UIWindow *window, NSDictionary *launchOptions) {{
    Class pdrCls = objc_getClass("PDRCore");
    if (!pdrCls) return;
    SEL initSel = sel_registerName("initEngineWihtOptions:withRunMode:");
    if ([pdrCls respondsToSelector:initSel]) {{
        ((void (*)(id, SEL, NSDictionary *, NSInteger))objc_msgSend)(pdrCls, initSel, launchOptions ?: @{{}}, 0);
    }}
    SEL instanceSel = sel_registerName("Instance");
    if ([pdrCls respondsToSelector:instanceSel]) {{
        id core = ((id (*)(id, SEL))objc_msgSend)(pdrCls, instanceSel);
        SEL containerSel = sel_registerName("setContainerView:");
        if (core && [core respondsToSelector:containerSel]) {{
            ((void (*)(id, SEL, UIView *))objc_msgSend)(core, containerSel, window.rootViewController.view);
        }}
        SEL startSel = sel_registerName("start");
        if (core && [core respondsToSelector:startSel]) {{
            ((void (*)(id, SEL))objc_msgSend)(core, startSel);
        }}
    }}
}}

@interface {_DEFAULT_SCENE_DELEGATE} : UIResponder <UIWindowSceneDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation {_DEFAULT_SCENE_DELEGATE}
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session options:(UISceneConnectionOptions *)options {{
    (void)session; (void)options;
    if (![scene isKindOfClass:[UIWindowScene class]]) return;
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    UIViewController *vc = [[UIViewController alloc] init];
    vc.view.backgroundColor = [UIColor systemBackgroundColor];
    self.window.rootViewController = vc;
    [self.window makeKeyAndVisible];
    AppleCrossBootPDRCore(self.window, nil);
}}
@end

@interface AppleCrossAppDelegate : UIResponder <UIApplicationDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation AppleCrossAppDelegate
- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)launchOptions {{
    (void)application;
    if (@available(iOS 13.0, *)) {{ return YES; }}
    self.window = [[UIWindow alloc] initWithFrame:[UIScreen mainScreen].bounds];
    UIViewController *vc = [[UIViewController alloc] init];
    vc.view.backgroundColor = [UIColor systemBackgroundColor];
    self.window.rootViewController = vc;
    [self.window makeKeyAndVisible];
    AppleCrossBootPDRCore(self.window, launchOptions);
    return YES;
}}
- (UISceneConfiguration *)application:(UIApplication *)application configurationForConnectingSceneSession:(UISceneSession *)connectingSceneSession options:(UISceneConnectionOptions *)options {{
    (void)application; (void)options;
    UISceneConfiguration *cfg = [[UISceneConfiguration alloc] initWithName:@"Default Configuration" sessionRole:connectingSceneSession.role];
    cfg.delegateClass = [{_DEFAULT_SCENE_DELEGATE} class];
    return cfg;
}}
@end

int main(int argc, char *argv[]) {{
    @autoreleasepool {{
        return UIApplicationMain(argc, argv, nil, NSStringFromClass([AppleCrossAppDelegate class]));
    }}
}}
"""


def _detect_uni_appid(www_dir: Path, explicit: str) -> str:
    if explicit.strip():
        return explicit.strip()
    manifest = www_dir / "manifest.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            app_id = str(data.get("id") or "").strip()
            if app_id:
                return app_id
        except Exception:
            pass
    raise ValueError(
        "uni-appid is required when www/manifest.json does not specify an 'id' field."
    )


def _stage_uniapp_resources(
    *,
    www_dir: Path,
    uni_appid: str,
    short_version: str,
    uni_sdk_dir: Path,
    res_dir: Path,
) -> tuple[list[str], list[str]]:
    """Stage Pandora/apps/<id>/www, control.xml, and return (framework_entries, bundle_entries)."""
    pandora_www = res_dir / "Pandora" / "apps" / uni_appid / "www"
    pandora_www.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(www_dir, pandora_www, symlinks=True, dirs_exist_ok=True)
    control_xml = (
        f'<HBuilder version="1.9.9"><apps>'
        f'<app appid="{uni_appid}" appver="{short_version}"/>'
        f"</apps></HBuilder>\n"
    )
    (res_dir / "control.xml").write_text(control_xml, encoding="utf-8", newline="\n")

    libs_dir = uni_sdk_dir / "Libs"
    if not libs_dir.is_dir():
        libs_dir = uni_sdk_dir / "SDK" / "Libs"
    bundles_dir = uni_sdk_dir / "Bundles"
    if not bundles_dir.is_dir():
        bundles_dir = uni_sdk_dir / "SDK" / "Bundles"

    fw_entries: list[str] = []
    if libs_dir.is_dir():
        for entry in sorted(libs_dir.iterdir()):
            if entry.name.endswith((".xcframework", ".framework", ".a")):
                fw_entries.append(str(entry))

    bundle_entries: list[str] = []
    if bundles_dir.is_dir():
        for entry in sorted(bundles_dir.iterdir()):
            if entry.is_dir() and entry.name.endswith(".bundle"):
                bundle_entries.append(str(entry))
    return fw_entries, bundle_entries


def _resolve_sdk_input(
    *,
    sdk_path: str,
    sdk_url: str,
    sdk_sha256: str,
    work_dir: Path,
    label: str,
) -> Path | None:
    if sdk_path.strip():
        src = Path(sdk_path.strip())
        if not src.exists():
            raise FileNotFoundError(f"{label} path not found: {src}")
        if src.is_file() and src.suffix.lower() == ".zip":
            extract_dir = work_dir / f"{label}-extracted"
            extract_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(src, "r") as zf:
                zf.extractall(extract_dir)
            xcfws = sorted(extract_dir.rglob("*.xcframework"))
            return xcfws[0] if xcfws else extract_dir
        return src
    if sdk_url.strip():
        zip_dst = work_dir / f"{label}.zip"
        download_file(sdk_url.strip(), zip_dst, expected_sha256=sdk_sha256)
        extract_dir = work_dir / f"{label}-extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_dst, "r") as zf:
            zf.extractall(extract_dir)
        xcfws = sorted(extract_dir.rglob("*.xcframework"))
        return xcfws[0] if xcfws else extract_dir
    return None


def package_miniapp(
    *,
    engine: str = "webview",
    app_name: str,
    bundle_id: str,
    display_name: str = "",
    version: str = "1",
    short_version: str = "1.0.0",
    min_ios_version: str = "16.0",
    min_macos_version: str = "13.0",
    www_dir: str = "",
    respect_safe_area: bool = False,
    build_macos_dmg: bool = False,
    sdk_path: str = "",
    sdk_url: str = "",
    sdk_sha256: str = "",
    ext_sdk_path: str = "",
    ext_sdk_url: str = "",
    miniapp_dir: str = "",
    miniapp_zip: str = "",
    applet_id: str = "",
    finclip_sdk_key: str = "",
    finclip_sdk_secret: str = "",
    finclip_api_server: str = "https://api.finclip.com",
    crypt_type: str = "SM",
    uni_sdk_dir: str = "",
    uni_appid: str = "",
    dcloud_appkey: str = "",
    dcloud_uniplugins: str = "",
    icon_path: str = "",
    info_plist_path: str = "",
    privacy_manifest_path: str = "",
    strip_symbols: bool = True,
    codesign_identity: str = "adhoc",
    p12_file: str = "",
    p12_base64: str = "",
    p12_password: str = "",
    mobileprovision_file: str = "",
    mobileprovision_base64: str = "",
    entitlements_path: str = "",
    package_format: str = "ipa",
    create_tipa: bool = False,
    output_dir: str = "dist-miniapp",
    ipa_out: str = "",
    check_linkage: bool = True,
    altstore_source_out: str = "",
    download_url: str = "",
    icon_url: str = "",
    tint_color: str = "#0366d6",
    developer_name: str = "",
    app_subtitle: str = "",
    localized_description: str = "",
    work_dir: Path | None = None,
) -> dict[str, object]:
    eng = (engine or "webview").strip().lower()
    if eng not in ("webview", "finclip", "uniapp"):
        raise ValueError(f"Unsupported miniapp engine {engine!r}; expected webview, finclip, or uniapp.")

    mask_secret(finclip_sdk_key)
    mask_secret(finclip_sdk_secret)
    mask_secret(dcloud_appkey)

    eff_format = "both" if create_tipa else package_format
    wd = work_dir or get_work_dir(prefix="apple-cross-miniapp-", register_scrub=True)
    register_scrub_path(wd)
    out_root = Path(os.path.abspath(output_dir.strip() or "dist-miniapp"))
    out_root.mkdir(parents=True, exist_ok=True)
    res_dir = wd / "staged-res"
    res_dir.mkdir(parents=True, exist_ok=True)

    ios_bin = wd / app_name
    fw_arg = ""
    bundles_arg = ""
    extra_plist_keys: dict[str, object] | None = None

    ios_clang = which_linux_tool("ios-arm64-clang") or "ios-arm64-clang"

    if eng == "webview":
        if not www_dir.strip():
            raise ValueError("engine 'webview' requires 'www-dir'.")
        src_www = Path(www_dir.strip())
        if not src_www.is_dir():
            raise FileNotFoundError(f"www-dir not found: {src_www}")
        shutil.copytree(src_www, res_dir / "www", symlinks=True, dirs_exist_ok=True)
        src_m = wd / "webview_main.m"
        src_m.write_text(
            render_webview_ios_main_m(respect_safe_area=respect_safe_area),
            encoding="utf-8",
            newline="\n",
        )
        run_cmd(
            [
                ios_clang,
                "-fobjc-arc",
                "-O2",
                str(src_m),
                "-framework", "UIKit",
                "-framework", "Foundation",
                "-framework", "WebKit",
                "-framework", "CoreGraphics",
                "-o", str(ios_bin),
            ]
        )
    elif eng == "finclip":
        sdk_xcfw = _resolve_sdk_input(
            sdk_path=sdk_path,
            sdk_url=sdk_url,
            sdk_sha256=sdk_sha256,
            work_dir=wd,
            label="finclip-sdk",
        )
        if sdk_xcfw is None:
            raise ValueError("engine 'finclip' requires 'sdk-path' or 'sdk-url'.")
        ext_xcfw = _resolve_sdk_input(
            sdk_path=ext_sdk_path,
            sdk_url=ext_sdk_url,
            sdk_sha256="",
            work_dir=wd,
            label="finclip-ext-sdk",
        )
        has_zip = False
        if miniapp_zip.strip():
            shutil.copy2(Path(miniapp_zip.strip()), res_dir / "miniapp.zip")
            has_zip = True
        elif miniapp_dir.strip():
            with zipfile.ZipFile(res_dir / "miniapp.zip", "w", zipfile.ZIP_DEFLATED) as zf:
                base = Path(miniapp_dir.strip())
                for fp in sorted(base.rglob("*")):
                    if fp.is_file():
                        zf.write(fp, fp.relative_to(base).as_posix())
            has_zip = True
        src_m = wd / "finclip_main.m"
        src_m.write_text(
            render_finclip_main_m(
                sdk_key=finclip_sdk_key,
                sdk_secret=finclip_sdk_secret,
                api_server=finclip_api_server,
                applet_id=applet_id,
                crypt_type=crypt_type,
                has_offline_zip=has_zip,
            ),
            encoding="utf-8",
            newline="\n",
        )
        cmd = [ios_clang, "-fobjc-arc", "-O2", "-ObjC", str(src_m), "-xcframework", str(sdk_xcfw)]
        fw_items = [str(sdk_xcfw)]
        if ext_xcfw is not None:
            cmd.extend(["-xcframework", str(ext_xcfw)])
            fw_items.append(str(ext_xcfw))
        for fw in (
            "WebKit", "JavaScriptCore", "UIKit", "Foundation", "Security",
            "SystemConfiguration", "AVFoundation", "CoreLocation", "Photos",
            "AudioToolbox", "QuartzCore", "CoreGraphics", "CoreTelephony",
            "MobileCoreServices",
        ):
            cmd.extend(["-framework", fw])
        cmd.extend(["-lc++", "-lz", "-lxml2", "-o", str(ios_bin)])
        run_cmd(cmd)
        fw_arg = ",".join(fw_items)
    else:  # uniapp
        if not uni_sdk_dir.strip() or not www_dir.strip():
            raise ValueError("engine 'uniapp' requires both 'uni-sdk-dir' and 'www-dir'.")
        src_www = Path(www_dir.strip())
        resolved_appid = _detect_uni_appid(src_www, uni_appid)
        fw_entries, bundle_entries = _stage_uniapp_resources(
            www_dir=src_www,
            uni_appid=resolved_appid,
            short_version=short_version,
            uni_sdk_dir=Path(uni_sdk_dir.strip()),
            res_dir=res_dir,
        )
        extra_plist_keys = {}
        if dcloud_appkey.strip():
            extra_plist_keys["dcloud_appkey"] = dcloud_appkey.strip()
        if dcloud_uniplugins.strip():
            extra_plist_keys["dcloud_uniplugins"] = json.loads(dcloud_uniplugins)
        src_m = wd / "uniapp_main.m"
        src_m.write_text(render_uniapp_main_m(), encoding="utf-8", newline="\n")
        cmd = [ios_clang, "-fobjc-arc", "-O2", "-ObjC", str(src_m)]
        for item in fw_entries:
            p = Path(item)
            if p.suffix.lower() == ".xcframework":
                cmd.extend(["-xcframework", item])
            elif p.suffix.lower() == ".framework":
                cmd.extend([f"-F{p.parent}", "-framework", p.stem])
            else:
                cmd.append(item)
        for fw in ("UIKit", "Foundation", "WebKit", "JavaScriptCore", "CoreGraphics", "QuartzCore"):
            cmd.extend(["-framework", fw])
        cmd.extend(["-lc++", "-lsqlite3", "-lz", "-liconv", "-lxml2", "-o", str(ios_bin)])
        run_cmd(cmd)
        fw_arg = ",".join(e for e in fw_entries if e.endswith((".xcframework", ".framework")))
        bundles_arg = ",".join(bundle_entries)

    res = package_ios(
        app_name=app_name,
        bundle_id=bundle_id,
        display_name=display_name,
        version=version,
        short_version=short_version,
        min_ios_version=min_ios_version,
        arm64_binary=str(ios_bin),
        icon_path=icon_path,
        info_plist_path=info_plist_path,
        privacy_manifest_path=privacy_manifest_path,
        resources_dir=str(res_dir),
        frameworks_dir=fw_arg,
        bundles_dir=bundles_arg,
        scene_delegate_class=_DEFAULT_SCENE_DELEGATE,
        extra_info_plist_keys=extra_plist_keys,
        strip_symbols=strip_symbols,
        codesign_identity=codesign_identity,
        p12_file=p12_file,
        p12_base64=p12_base64,
        p12_password=p12_password,
        mobileprovision_file=mobileprovision_file,
        mobileprovision_base64=mobileprovision_base64,
        entitlements_path=entitlements_path,
        package_format=eff_format,
        output_dir=str(out_root),
        ipa_out=ipa_out,
        check_linkage=check_linkage,
        altstore_source_out=altstore_source_out,
        download_url=download_url,
        icon_url=icon_url,
        tint_color=tint_color,
        developer_name=developer_name,
        app_subtitle=app_subtitle,
        localized_description=localized_description,
        work_dir=wd,
    )

    dmg_arm64_path = ""
    if eng == "webview" and build_macos_dmg:
        from src.package_macos import package_macos

        mac_clang = which_linux_tool("macos-arm64-clang") or "macos-arm64-clang"
        mac_bin = wd / f"{app_name}-macos"
        mac_m = wd / "webview_macos_main.m"
        mac_m.write_text(
            render_webview_macos_main_m(title=display_name.strip() or app_name),
            encoding="utf-8",
            newline="\n",
        )
        run_cmd(
            [
                mac_clang,
                "-fobjc-arc",
                "-O2",
                str(mac_m),
                "-framework", "Cocoa",
                "-framework", "WebKit",
                "-o", str(mac_bin),
            ]
        )
        mac_res = package_macos(
            app_name=app_name,
            bundle_id=bundle_id,
            version=short_version,
            min_macos_version=min_macos_version,
            arm64_binary=str(mac_bin),
            resources_dir=str(res_dir),
            icon_path=icon_path,
            strip_symbols=strip_symbols,
            output_dir=str(out_root / "macos"),
        )
        dmg_arm64_path = str(mac_res.get("dmg-arm64-path") or mac_res.get("dmg_arm64_path") or "")

    return {
        "app-path": str(res.get("app-path", "")),
        "ipa-path": str(res.get("ipa-path", "")),
        "tipa-path": str(res.get("tipa-path", "")),
        "dmg-arm64-path": dmg_arm64_path,
        "altstore-source-path": str(res.get("altstore-source-path", "")),
    }


def run() -> dict[str, object]:
    result = package_miniapp(
        engine=get_input("engine", "webview"),
        app_name=get_input("app-name", ""),
        bundle_id=get_input("bundle-id", ""),
        display_name=get_input("display-name", ""),
        version=get_input("version", "1"),
        short_version=get_input("short-version", "1.0.0"),
        min_ios_version=get_input("min-ios-version", "16.0"),
        min_macos_version=get_input("min-macos-version", "13.0"),
        www_dir=get_input("www-dir", ""),
        respect_safe_area=get_bool_input("respect-safe-area", False),
        build_macos_dmg=get_bool_input("build-macos-dmg", False),
        sdk_path=get_input("sdk-path", ""),
        sdk_url=get_input("sdk-url", ""),
        sdk_sha256=get_input("sdk-sha256", ""),
        ext_sdk_path=get_input("ext-sdk-path", ""),
        ext_sdk_url=get_input("ext-sdk-url", ""),
        miniapp_dir=get_input("miniapp-dir", ""),
        miniapp_zip=get_input("miniapp-zip", ""),
        applet_id=get_input("applet-id", ""),
        finclip_sdk_key=get_input("finclip-sdk-key", ""),
        finclip_sdk_secret=get_input("finclip-sdk-secret", ""),
        finclip_api_server=get_input("finclip-api-server", "https://api.finclip.com"),
        crypt_type=get_input("crypt-type", "SM"),
        uni_sdk_dir=get_input("uni-sdk-dir", ""),
        uni_appid=get_input("uni-appid", ""),
        dcloud_appkey=get_input("dcloud-appkey", ""),
        dcloud_uniplugins=get_input("dcloud-uniplugins", ""),
        icon_path=get_input("icon-path", ""),
        info_plist_path=get_input("info-plist-path", ""),
        privacy_manifest_path=get_input("privacy-manifest-path", ""),
        strip_symbols=get_bool_input("strip-symbols", True),
        codesign_identity=get_input("codesign-identity", "adhoc"),
        p12_file=get_input("p12-file", ""),
        p12_base64=get_input("p12-base64", ""),
        p12_password=get_input("p12-password", ""),
        mobileprovision_file=get_input("mobileprovision-file", ""),
        mobileprovision_base64=get_input("mobileprovision-base64", ""),
        entitlements_path=get_input("entitlements-path", ""),
        package_format=get_input("package-format", "ipa"),
        create_tipa=get_bool_input("create-tipa", False),
        output_dir=get_input("output-dir", "dist-miniapp"),
        ipa_out=get_input("ipa-out", ""),
        check_linkage=get_bool_input("check-linkage", True),
        altstore_source_out=get_input("altstore-source-out", ""),
        download_url=get_input("download-url", ""),
        icon_url=get_input("icon-url", ""),
        tint_color=get_input("tint-color", "#0366d6"),
        developer_name=get_input("developer-name", ""),
        app_subtitle=get_input("app-subtitle", ""),
        localized_description=get_input("localized-description", ""),
    )
    for k, v in result.items():
        set_github_output(k, str(v))
    log_info(f"Packaged miniapp/webview bundle: {result['app-path']}")
    return result
