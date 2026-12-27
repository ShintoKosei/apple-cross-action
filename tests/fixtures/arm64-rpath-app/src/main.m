#import <Foundation/Foundation.h>
#include <stdint.h>
#include <stdio.h>

extern int32_t demo_runtime_check(void);

int main(void) {
    @autoreleasepool {
        int32_t lib_tier = demo_runtime_check();
        int32_t app_tier = 12;
        if (@available(macOS 13.0, *)) {
            app_tier = 13;
        }
        if (@available(macOS 14.0, *)) {
            app_tier = 14;
        }
        printf("RpathDemo ok (lib_tier=%d, app_tier=%d)\n", lib_tier, app_tier);
    }
    return 0;
}
