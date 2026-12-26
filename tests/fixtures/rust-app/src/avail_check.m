#import <AppKit/AppKit.h>
#import <CoreFoundation/CoreFoundation.h>
#import <Foundation/Foundation.h>
#include <stdint.h>

/*
 * Verifies AppKit + CoreFoundation linkage and emits a runtime
 * ___isPlatformVersionAtLeast check (against macOS 14.0 on a 13.0
 * deployment target) so libclang_rt.osx.a linkage is exercised.
 */
int32_t smoke_check_macos_runtime(void) {
    int32_t version_tier = 0;
    if (@available(macOS 13.0, *)) {
        version_tier = 13;
    }
    if (@available(macOS 14.0, *)) {
        version_tier = 14;
    }
    @autoreleasepool {
        CFStringRef label = CFSTR("macos-cross-action-rust-smoke");
        CFIndex len = CFStringGetLength(label);
        Class app_class = [NSApplication class];
        if (len > 0 && app_class != Nil) {
            return version_tier;
        }
    }
    return -1;
}
