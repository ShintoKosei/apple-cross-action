#import "SmokeKit.h"
#import <CoreMotion/CoreMotion.h>
#import <Metal/MTLAccelerationStructureTypes.h>
#import <Metal/Metal.h>
#import <QuartzCore/QuartzCore.h>
#import <UIKit/UIKit.h>
#include <cmath>

NSString *SmokeKitGreeting(void) {
    if (@available(iOS 17.0, *)) {
        return [NSString stringWithFormat:@"iOS17+ SmokeKit (%zu)", sizeof(MTLPackedFloat3)];
    }
    return @"iOS SmokeKit";
}

float SmokeKitComputeInfinityTest(void) {
    return std::isinf(INFINITY) ? 1.0f : 0.0f;
}
