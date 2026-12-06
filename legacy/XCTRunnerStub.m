// Minimal XCTest runner host for iOS 15/16 devices.
//
// Xcode 26+ only ships an XCTRunner host that references XCTest symbols added
// in iOS 17 (e.g. XCTCommandLineToolHelper), so it fails to load against the
// XCTest that the iOS 16 DeveloperDiskImage provides. This stub replaces it:
// it brings up a UIApplication and hands control to the DDI's _XCTestMain,
// which initializes XCTestDriver from the environment the launcher
// (pymobiledevice3 xcuitest) set up and runs the test bundle (WDA).

#import <UIKit/UIKit.h>
#include <dlfcn.h>

typedef void (*XCTestMainFn)(id configuration);

@interface WDALegacyRunnerDelegate : UIResponder <UIApplicationDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation WDALegacyRunnerDelegate

- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)launchOptions
{
  self.window = [[UIWindow alloc] initWithFrame:UIScreen.mainScreen.bounds];
  self.window.rootViewController = [UIViewController new];
  [self.window makeKeyAndVisible];

  // Schedule on the run loop, not on the GCD main queue: the test runs forever
  // inside this block and WDA routes its HTTP handlers through the main queue,
  // which is never drained while a main-queue block is still executing.
  CFRunLoopPerformBlock(CFRunLoopGetMain(), kCFRunLoopCommonModes, ^{
    void *handle = dlopen("/Developer/Library/Frameworks/XCTest.framework/XCTest", RTLD_NOW | RTLD_GLOBAL);
    XCTestMainFn xctestMain = handle ? (XCTestMainFn)dlsym(handle, "_XCTestMain") : NULL;
    if (xctestMain == NULL) {
      NSLog(@"WDALegacyRunner: cannot load _XCTestMain (%s); is the DeveloperDiskImage mounted?", dlerror());
      exit(1);
    }
    xctestMain(nil);  // runs the test bundle and exits the process when done
  });
  return YES;
}

@end

int main(int argc, char *argv[])
{
  @autoreleasepool {
    return UIApplicationMain(argc, argv, nil, NSStringFromClass([WDALegacyRunnerDelegate class]));
  }
}
