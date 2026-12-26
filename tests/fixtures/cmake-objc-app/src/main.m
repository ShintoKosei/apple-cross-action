#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <stdio.h>
#include <string.h>

static int check_runtime_availability(void) {
    int tier = 0;
    if (@available(macOS 13.0, *)) {
        tier = 13;
    }
    if (@available(macOS 14.0, *)) {
        tier = 14;
    }
    return tier;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        int tier = check_runtime_availability();
        id<MTLDevice> device = MTLCreateSystemDefaultDevice();
        const char *gpuName = device ? [[device name] UTF8String] : "none";

        if (argc > 1 && strcmp(argv[1], "--smoke-check") == 0) {
            printf("cmake-objc-app ok (tier=%d, metal_device=%s)\n", tier, gpuName);
            return 0;
        }

        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];

        NSRect frame = NSMakeRect(0, 0, 560, 360);
        NSWindowStyleMask style = NSWindowStyleMaskTitled |
                                  NSWindowStyleMaskClosable |
                                  NSWindowStyleMaskMiniaturizable |
                                  NSWindowStyleMaskResizable;
        NSWindow *window = [[NSWindow alloc] initWithContentRect:frame
                                                       styleMask:style
                                                         backing:NSBackingStoreBuffered
                                                           defer:NO];
        [window setTitle:[NSString stringWithFormat:@"SmokeObjCApp (Metal: %s, tier: %d)", gpuName, tier]];
        [window center];
        [window makeKeyAndOrderFront:nil];
        [app activateIgnoringOtherApps:YES];
        [app run];
    }
    return 0;
}
