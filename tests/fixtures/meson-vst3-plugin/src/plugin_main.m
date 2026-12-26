#import <CoreFoundation/CoreFoundation.h>
#import <Foundation/Foundation.h>
#include <stdint.h>

__attribute__((visibility("default")))
int32_t smoke_vst3_plugin_entry(void) {
    int32_t tier = 13;
    if (@available(macOS 14.0, *)) {
        tier = 14;
    }
    @autoreleasepool {
        CFStringRef label = CFSTR("macos-cross-action-vst3-smoke");
        if (CFStringGetLength(label) > 0) {
            return tier;
        }
    }
    return 0;
}
