#import <Foundation/Foundation.h>
#include <stdint.h>

__attribute__((visibility("default")))
int32_t demo_runtime_check(void) {
    int32_t tier = 12;
    if (@available(macOS 13.0, *)) {
        tier = 13;
    }
    if (@available(macOS 14.0, *)) {
        tier = 14;
    }
    @autoreleasepool {
        NSString *tag = @"rpath-demo-lib";
        return [tag length] > 0 ? tier : -1;
    }
}
