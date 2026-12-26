package main

/*
#cgo CFLAGS: -x objective-c -fobjc-arc -Wno-unused-command-line-argument
#cgo LDFLAGS: -framework Cocoa -framework CoreFoundation

#include <stdint.h>
#import <Cocoa/Cocoa.h>
#import <CoreFoundation/CoreFoundation.h>

static int32_t smokeCheckCocoa(void) {
    int32_t tier = 0;
    if (@available(macOS 13.0, *)) {
        tier = 13;
    }
    if (@available(macOS 14.0, *)) {
        tier = 14;
    }
    @autoreleasepool {
        CFStringRef label = CFSTR("macos-cross-action-go-cgo-smoke");
        if (CFStringGetLength(label) > 0 && [NSApplication class] != Nil) {
            return tier;
        }
    }
    return -1;
}
*/
import "C"

import (
	"fmt"
	"runtime"
)

func main() {
	tier := int(C.smokeCheckCocoa())
	fmt.Printf("go-cgo-smoke ok (arch=%s, runtime_tier=%d)\n", runtime.GOARCH, tier)
}
