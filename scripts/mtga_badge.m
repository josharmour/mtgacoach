// mtga_badge.m — Lightweight dylib injected into MTGA on macOS for multi-account runs.
//
// Features (all opt-in via environment variables):
// 1. MTGACOACH_PREFS_DOMAIN  -> Isolates Unity PlayerPrefs (NSUserDefaults + CFPreferences)
//                               to a separate macOS plist domain (e.g. com.wizards.mtga.acct2)
//                               so Account 2 remembers its own WAS-RefreshToken and never
//                               reads or overwrites Account 1's com.wizards.mtga.plist.
// 2. MTGACOACH_ARENA_ICON    -> Sets the running Arena app's Dock icon to a badged PNG.
// 3. MTGACOACH_INSTANCE_LABEL-> Titles Arena windows "MTGA · <label>" (e.g. "MTGA · Account 2").

#import <Cocoa/Cocoa.h>
#import <CoreFoundation/CoreFoundation.h>
#import <objc/runtime.h>
#import <stdlib.h>
#import <string.h>

static NSUserDefaults *s_isolatedDefaults = nil;
static CFStringRef s_prefsDomainCF = NULL;

static CFStringRef mtga_resolve_app_id(CFStringRef applicationID) {
    if (s_prefsDomainCF == NULL || applicationID == NULL) {
        return applicationID;
    }
    if (applicationID == kCFPreferencesCurrentApplication ||
        CFEqual(applicationID, kCFPreferencesCurrentApplication) ||
        CFEqual(applicationID, CFSTR("com.wizards.mtga"))) {
        return s_prefsDomainCF;
    }
    return applicationID;
}

static CFPropertyListRef mtga_CFPreferencesCopyAppValue(CFStringRef key, CFStringRef applicationID) {
    return CFPreferencesCopyAppValue(key, mtga_resolve_app_id(applicationID));
}

static void mtga_CFPreferencesSetAppValue(CFStringRef key, CFPropertyListRef value, CFStringRef applicationID) {
    CFPreferencesSetAppValue(key, value, mtga_resolve_app_id(applicationID));
}

static Boolean mtga_CFPreferencesAppSynchronize(CFStringRef applicationID) {
    return CFPreferencesAppSynchronize(mtga_resolve_app_id(applicationID));
}

static Boolean mtga_CFPreferencesGetAppBooleanValue(CFStringRef key, CFStringRef applicationID, Boolean *keyExistsAndHasValidFormat) {
    return CFPreferencesGetAppBooleanValue(key, mtga_resolve_app_id(applicationID), keyExistsAndHasValidFormat);
}

static CFIndex mtga_CFPreferencesGetAppIntegerValue(CFStringRef key, CFStringRef applicationID, Boolean *keyExistsAndHasValidFormat) {
    return CFPreferencesGetAppIntegerValue(key, mtga_resolve_app_id(applicationID), keyExistsAndHasValidFormat);
}

#define DYLD_INTERPOSE(_replacement, _replacee) \
    __attribute__((used)) static struct { const void *replacement; const void *replacee; } _interpose_##_replacee \
    __attribute__((section("__DATA,__interpose"))) = { (const void *)(unsigned long)&_replacement, (const void *)(unsigned long)&_replacee };

DYLD_INTERPOSE(mtga_CFPreferencesCopyAppValue, CFPreferencesCopyAppValue)
DYLD_INTERPOSE(mtga_CFPreferencesSetAppValue, CFPreferencesSetAppValue)
DYLD_INTERPOSE(mtga_CFPreferencesAppSynchronize, CFPreferencesAppSynchronize)
DYLD_INTERPOSE(mtga_CFPreferencesGetAppBooleanValue, CFPreferencesGetAppBooleanValue)
DYLD_INTERPOSE(mtga_CFPreferencesGetAppIntegerValue, CFPreferencesGetAppIntegerValue)

@interface NSUserDefaults (MtgaCoachIsolation)
+ (NSUserDefaults *)mtgacoach_standardUserDefaults;
@end

@implementation NSUserDefaults (MtgaCoachIsolation)
+ (NSUserDefaults *)mtgacoach_standardUserDefaults {
    if (s_isolatedDefaults != nil) {
        return s_isolatedDefaults;
    }
    // Calls original implementation because methods are exchanged.
    return [self mtgacoach_standardUserDefaults];
}
@end

static void mtga_install_prefs_isolation(void) {
    const char *domain = getenv("MTGACOACH_PREFS_DOMAIN");
    if (!domain || !domain[0]) {
        return;
    }
    @autoreleasepool {
        NSString *suite = [NSString stringWithUTF8String:domain];
        if (!suite.length) {
            return;
        }
        // Create suite defaults BEFORE swizzling so initWithSuiteName cannot recurse.
        NSUserDefaults *defaults = [[NSUserDefaults alloc] initWithSuiteName:suite];
        if (!defaults) {
            return;
        }
        s_prefsDomainCF = CFStringCreateCopy(kCFAllocatorDefault, (__bridge CFStringRef)suite);
        s_isolatedDefaults = defaults;

        Method orig = class_getClassMethod([NSUserDefaults class], @selector(standardUserDefaults));
        Method repl = class_getClassMethod([NSUserDefaults class], @selector(mtgacoach_standardUserDefaults));
        if (orig && repl) {
            method_exchangeImplementations(orig, repl);
        }
    }
}

static NSImage *s_badgeIcon = nil;
static NSString *s_windowTitle = nil;

static void mtga_apply_badge(void) {
    if (!NSApp) {
        return;
    }
    if (s_badgeIcon) {
        [NSApp setApplicationIconImage:s_badgeIcon];
    }
    if (s_windowTitle.length) {
        for (NSWindow *win in [NSApp windows]) {
            if (!win || ![win isVisible]) {
                continue;
            }
            NSString *cur = [win title];
            if (![cur isEqualToString:s_windowTitle]) {
                [win setTitle:s_windowTitle];
            }
        }
    }
}

static void mtga_install_ui_badge(void) {
    const char *iconPath = getenv("MTGACOACH_ARENA_ICON");
    const char *label = getenv("MTGACOACH_INSTANCE_LABEL");
    if ((!iconPath || !iconPath[0]) && (!label || !label[0])) {
        return;
    }

    @autoreleasepool {
        if (iconPath && iconPath[0]) {
            NSString *p = [NSString stringWithUTF8String:iconPath];
            s_badgeIcon = [[NSImage alloc] initWithContentsOfFile:p];
        }
        if (label && label[0]) {
            NSString *l = [NSString stringWithUTF8String:label];
            s_windowTitle = [NSString stringWithFormat:@"MTGA · %@", l];
        }

        NSNotificationCenter *nc = [NSNotificationCenter defaultCenter];
        [nc addObserverForName:NSApplicationDidFinishLaunchingNotification
                        object:nil
                         queue:[NSOperationQueue mainQueue]
                    usingBlock:^(__unused NSNotification *note) {
            mtga_apply_badge();
        }];
        [nc addObserverForName:NSWindowDidBecomeMainNotification
                        object:nil
                         queue:[NSOperationQueue mainQueue]
                    usingBlock:^(__unused NSNotification *note) {
            mtga_apply_badge();
        }];

        // Apply periodically during Unity startup and occasionally thereafter.
        dispatch_async(dispatch_get_main_queue(), ^{
            __block int ticks = 0;
            [NSTimer scheduledTimerWithTimeInterval:0.5 repeats:YES block:^(NSTimer *timer) {
                mtga_apply_badge();
                ticks++;
                if (ticks >= 30) {
                    [timer invalidate];
                    [NSTimer scheduledTimerWithTimeInterval:3.0 repeats:YES block:^(__unused NSTimer *slow) {
                        mtga_apply_badge();
                    }];
                }
            }];
        });
    }
}

__attribute__((constructor))
static void mtga_badge_init(void) {
    mtga_install_prefs_isolation();
    mtga_install_ui_badge();
}
